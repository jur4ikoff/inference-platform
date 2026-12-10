package infrastructure

import (
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"net"
	"net/mail"
	"net/smtp"
	"time"
)

type VerificationMailer struct {
	address, host, from, username, password string
	requireTLS                              bool
}

func NewVerificationMailer(address, from, username, password string, requireTLS bool) (*VerificationMailer, error) {
	host, port, err := net.SplitHostPort(address)
	if err != nil || host == "" || port == "" {
		return nil, errors.New("MFA_SMTP_ADDR must be host:port")
	}
	sender, err := mail.ParseAddress(from)
	if err != nil || sender.Address != from {
		return nil, errors.New("MFA_SMTP_FROM must be a mailbox address")
	}
	if (username == "") != (password == "") {
		return nil, errors.New("MFA_SMTP_USERNAME and MFA_SMTP_PASSWORD must be set together")
	}
	return &VerificationMailer{address: address, host: host, from: from, username: username, password: password, requireTLS: requireTLS || username != ""}, nil
}

func (m *VerificationMailer) SendVerificationCode(ctx context.Context, address, code string) error {
	recipient, err := mail.ParseAddress(address)
	if err != nil || recipient.Address != address {
		return errors.New("invalid verification email address")
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	conn, err := (&net.Dialer{}).DialContext(ctx, "tcp", m.address)
	if err != nil {
		return err
	}
	defer conn.Close()
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer stop()

	client, err := smtp.NewClient(conn, m.host)
	if err != nil {
		return err
	}
	defer client.Close()
	if err := m.secureConnection(client); err != nil {
		return err
	}
	if err := client.Mail(m.from); err != nil {
		return err
	}
	if err := client.Rcpt(address); err != nil {
		return err
	}
	body, err := client.Data()
	if err != nil {
		return err
	}
	if _, err := fmt.Fprintf(body, "From: %s\r\nTo: %s\r\nSubject: Verification code\r\n\r\nVerification code: %s\r\nValid for 5 minutes.\r\n", m.from, address, code); err != nil {
		return err
	}
	return body.Close()
}

func (m *VerificationMailer) secureConnection(client *smtp.Client) error {
	if ok, _ := client.Extension("STARTTLS"); ok {
		if err := client.StartTLS(&tls.Config{ServerName: m.host, MinVersion: tls.VersionTLS12}); err != nil {
			return err
		}
	} else if m.requireTLS {
		return errors.New("SMTP relay does not support STARTTLS")
	}
	if m.username != "" {
		if err := client.Auth(smtp.PlainAuth("", m.username, m.password, m.host)); err != nil {
			return err
		}
	}
	return nil
}
