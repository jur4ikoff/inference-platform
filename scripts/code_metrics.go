// code_metrics checks handwritten Go application code and writes its complexity metrics.
package main

import (
	"bytes"
	"encoding/csv"
	"errors"
	"flag"
	"fmt"
	"go/ast"
	"go/parser"
	"go/scanner"
	"go/token"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
)

type counts map[string]int

func (c counts) total() int {
	total := 0
	for _, count := range c {
		total += count
	}
	return total
}

type metrics struct {
	position            token.Position
	name                string
	cyclomatic          int
	operators, operands counts
}

func main() {
	limit := flag.Int("max-cyclomatic", 10, "maximum allowed cyclomatic complexity")
	output := flag.String("output", "test-results/code-metrics/go.csv", "CSV report path")
	flag.Parse()
	if err := run(*limit, *output); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run(limit int, output string) error {
	paths, err := goPaths()
	if err != nil {
		return err
	}
	var results []metrics
	for _, path := range paths {
		fileResults, err := analyze(path)
		if err != nil {
			return err
		}
		results = append(results, fileResults...)
	}
	if len(results) == 0 {
		return errors.New("code metrics: no Go functions found")
	}
	if err := writeReport(output, results); err != nil {
		return err
	}
	return checkCyclomatic(results, limit, output)
}

func goPaths() ([]string, error) {
	out, err := exec.Command("git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.go").Output()
	if err != nil {
		return nil, fmt.Errorf("list Go source files: %w", err)
	}
	var paths []string
	seen := make(map[string]bool)
	for _, field := range bytes.Split(out, []byte{0}) {
		path := string(field)
		if path != "" && !strings.HasSuffix(path, "_test.go") && !seen[path] {
			paths = append(paths, path)
			seen[path] = true
		}
	}
	return paths, nil
}

func analyze(path string) ([]metrics, error) {
	source, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		// A tracked source file can have been deleted in the worktree.
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	files := token.NewFileSet()
	file, err := parser.ParseFile(files, path, source, parser.ParseComments|parser.SkipObjectResolution)
	if err != nil {
		return nil, err
	}
	if ast.IsGenerated(file) {
		return nil, nil
	}

	var results []metrics
	add := func(node ast.Node, body *ast.BlockStmt, name string) {
		start, end := files.PositionFor(node.Pos(), false), files.PositionFor(node.End(), false)
		operators, operands := halsteadTokens(source[start.Offset:end.Offset])
		results = append(results, metrics{start, name, cyclomatic(body), operators, operands})
	}
	ast.Inspect(file, func(node ast.Node) bool {
		switch node := node.(type) {
		case *ast.FuncDecl:
			if node.Body != nil {
				add(node, node.Body, functionName(node, files, source))
			}
		case *ast.FuncLit:
			add(node, node.Body, "<func literal>")
		}
		return true
	})
	return results, nil
}

func functionName(fn *ast.FuncDecl, files *token.FileSet, source []byte) string {
	if fn.Recv == nil {
		return fn.Name.Name
	}
	receiver := fn.Recv.List[0].Type
	start := files.PositionFor(receiver.Pos(), false).Offset
	end := files.PositionFor(receiver.End(), false).Offset
	return "(" + string(source[start:end]) + ")." + fn.Name.Name
}

func cyclomatic(body *ast.BlockStmt) int {
	value := 1
	ast.Inspect(body, func(node ast.Node) bool {
		switch node := node.(type) {
		case *ast.FuncLit:
			return false // A closure has its own entry point and report row.
		case *ast.IfStmt, *ast.ForStmt, *ast.RangeStmt:
			value++
		case *ast.CaseClause:
			if node.List != nil {
				value++
			}
		case *ast.CommClause:
			if node.Comm != nil {
				value++
			}
		case *ast.BinaryExpr:
			if node.Op == token.LAND || node.Op == token.LOR {
				value++
			}
		}
		return true
	})
	return value
}

func halsteadTokens(source []byte) (counts, counts) {
	operators, operands := counts{}, counts{}
	var lexer scanner.Scanner
	lexer.Init(token.NewFileSet().AddFile("", -1, len(source)), source, nil, 0)
	for {
		_, kind, literal := lexer.Scan()
		switch kind {
		case token.EOF:
			return operators, operands
		case token.IDENT, token.INT, token.FLOAT, token.IMAG, token.CHAR, token.STRING:
			operands[literal]++
		case token.SEMICOLON, token.COMMA, token.RPAREN, token.RBRACK, token.RBRACE:
			// Count paired delimiters only once and omit list/statement separators.
		default:
			operators[kind.String()]++
		}
	}
}

func writeReport(path string, results []metrics) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	file, err := os.Create(path)
	if err != nil {
		return err
	}
	return errors.Join(writeCSV(file, results), file.Close())
}

func writeCSV(file *os.File, results []metrics) error {
	writer := csv.NewWriter(file)
	header := []string{"file", "line", "column", "function", "cyclomatic", "unique_operators",
		"unique_operands", "total_operators", "total_operands", "vocabulary", "length",
		"volume", "difficulty", "effort"}
	if err := writer.Write(header); err != nil {
		return err
	}
	for _, result := range results {
		if err := writer.Write(result.csvRow()); err != nil {
			return err
		}
	}
	writer.Flush()
	return writer.Error()
}

func (m metrics) csvRow() []string {
	n1, n2 := len(m.operators), len(m.operands)
	N1, N2 := m.operators.total(), m.operands.total()
	vocabulary, length := n1+n2, N1+N2
	volume, difficulty := 0.0, 0.0
	if vocabulary > 0 {
		volume = float64(length) * math.Log2(float64(vocabulary))
	}
	if n2 > 0 {
		difficulty = float64(n1) / 2 * float64(N2) / float64(n2)
	}
	row := []string{m.position.Filename, strconv.Itoa(m.position.Line), strconv.Itoa(m.position.Column),
		m.name, strconv.Itoa(m.cyclomatic), strconv.Itoa(n1), strconv.Itoa(n2), strconv.Itoa(N1),
		strconv.Itoa(N2), strconv.Itoa(vocabulary), strconv.Itoa(length)}
	for _, value := range []float64{volume, difficulty, difficulty * volume} {
		row = append(row, strconv.FormatFloat(value, 'f', 2, 64))
	}
	return row
}

func checkCyclomatic(results []metrics, limit int, output string) error {
	maximum, violations := 0, 0
	for _, result := range results {
		maximum = max(maximum, result.cyclomatic)
		if result.cyclomatic > limit {
			fmt.Fprintf(os.Stderr, "%s: %s has cyclomatic complexity %d (maximum %d)\n",
				result.position, result.name, result.cyclomatic, limit)
			violations++
		}
	}
	fmt.Printf("Go metrics: %d functions, maximum cyclomatic complexity %d, Halstead report %s\n",
		len(results), maximum, output)
	if violations > 0 {
		return fmt.Errorf("%d Go functions exceed the cyclomatic complexity limit of %d", violations, limit)
	}
	return nil
}
