# Лабораторная работа № 7. Статический анализ Go-кода

## Запуск

```sh
make lint
```

Команда запускает ручной хук `go-code-metrics` через `prek`. Анализ охватывает рукописный Go-код сервисов и общих модулей, включая анонимные функции. Файлы `*_test.go` и сгенерированный Go-код исключены из области метрик. При значении 11 и выше команда завершается ошибкой и указывает файл, строку и функцию.

В GitHub Actions проверка выполняется в отдельном задании `lint`. После него последовательно запускаются `unit`, `integration` и `e2e`. CSV сохраняется в артефакте `go-code-metrics`, а локально доступен по пути `test-results/code-metrics/go.csv`. Для каждой функции отчёт содержит цикломатическую сложность, число операторов и операндов, словарь, длину, объём, трудность и усилие по Холстеду. Порог в задании задан для цикломатической сложности.

## Как считаются метрики

Цикломатическая сложность — число линейно независимых путей в графе управления функции. Функция без развилок получает 1. В анализаторе Go к этому значению добавляется по единице за `if`, цикл, ветку `case` без `default`, а также оператор короткого замыкания `&&` или `||`. Например, один `if a && b` даёт 3. Анонимные функции считаются отдельно.

Для метрик Холстеда идентификаторы и литералы считаются операндами, ключевые слова и знаки операций — операторами. Парные скобки учитываются один раз, комментарии, запятые и точки с запятой опускаются. Словарь — число разных операторов и операндов, длина — число их появлений. Объём равен длине, умноженной на логарифм словаря по основанию 2. Трудность равна половине числа разных операторов, умноженной на отношение числа появлений операндов к числу разных операндов. Усилие равно произведению объёма и трудности.

## Функции, которые превышали 10

До рефакторинга порог превышали **42 функции** рукописного Go-кода приложения, максимум был **39**. После рефакторинга максимум составил **10**. Для сопоставимости обе колонки измерены одним инструментом, `gocyclo` v0.6.0. В отличие от проверки в `prek`, `gocyclo` включает ветвления вложенной анонимной функции в балл внешней. Оба анализатора после рефакторинга показали максимум 10.

| Функция | До | После | Что изменилось |
| --- | ---: | ---: | --- |
| [`inference-service · run`](../inference-service/cmd/main.go#L39) | 39 | 6 | Настройка отделена от запуска. База, HTTP/gRPC и завершение работы вынесены в отдельные функции. |
| [`inference-service · (*DeploymentManager).reconcileContainer`](../inference-service/internal/manager/deployment.go#L187) | 35 | 10 | Определение состояния контейнера, запись перехода и обновление маршрута разделены. |
| [`user-service · (*ProjectRepository).ChangeMember`](../user-service/internal/repository/project_repository.go#L268) | 30 | 10 | Авторизация под блокировкой, проверка последнего тимлида, изменение участника и аудит разделены. |
| [`user-service · lockedProject`](../user-service/internal/repository/project_repository.go#L117) | 29 | 6 | Чтение проекта и прав под блокировкой отделено от проверки разрешений на действие. |
| [`utils · Verify`](../utils/authjwt/authjwt.go#L106) | 25 | 8 | Разбор заголовка, подбор ключа и разбор claims отделены от проверки подписи. |
| [`inference-service · (*ProxyManager).Upsert`](../inference-service/internal/manager/proxy.go#L86) | 24 | 9 | Валидация маршрута и построение HTTP-прокси отделены от обновления реестра. |
| [`inference-service · NewProxyManager`](../inference-service/internal/manager/proxy.go#L41) | 21 | 4 | Разбор адреса отделён от нормализации хоста и порта. |
| [`user-service · (*UserRepository).UseEmailChallenge`](../user-service/internal/repository/login_security.go#L95) | 20 | 10 | Блокировка учётной записи и обработка неверного кода выделены из транзакции проверки. |
| [`user-service · run`](../user-service/cmd/main.go#L33) | 20 | 8 | Сборка роутера, настройка HTTP-обработчиков и управление сервером разделены. |
| [`utils · validClaims`](../utils/authjwt/authjwt.go#L197) | 19 | 10 | Ограничения по времени и проверка доступа к проекту вынесены в отдельные функции. |
| [`model-service · (RetryHTTPReads).RoundTrip`](../model-service/internal/transport/http_retry.go#L13) | 19 | 10 | Правила повторной попытки, обработка тела ответа и ожидание вынесены из основного цикла. |
| [`user-service/config · Load`](../user-service/internal/config/config.go#L63) | 19 | 10 | Чтение настроек хеширования и пула БД отделено от общей загрузки конфигурации. |
| [`model-service · (*Handler).createDeployment`](../model-service/internal/api/handler.go#L183) | 18 | 9 | Валидация ключа идемпотентности и преобразование ошибок выделены отдельно. |
| [`model-service · protectedAction`](../model-service/internal/api/auth.go#L58) | 18 | 8 | Разбор пути отделён от определения разрешения по HTTP-методу. |
| [`model-service · main`](../model-service/cmd/main.go#L34) | 18 | 7 | Инициализация пулов БД, сборка HTTP-обработчика и жизненный цикл сервера разделены. |
| [`user-service · (*UserService).UpdateUser`](../user-service/internal/service/user_service.go#L307) | 18 | 10 | Подготовка обновления профиля и хеширование пароля выделены из записи пользователя. |
| [`user-service · (*RoleService).UpdateRole`](../user-service/internal/service/role_service.go#L104) | 18 | 7 | Пустое обновление проверяется отдельно по полям проекта и модели. |
| [`user-service · parseArgon2id`](../user-service/internal/infrastructure/password_hasher.go#L153) | 18 | 9 | Проверка допустимых параметров Argon2 и декодирование соли и хеша выделены отдельно. |
| [`inference-service/config · Load`](../inference-service/internal/config/config.go#L49) | 17 | 9 | Настройки PostgreSQL и интервалы менеджера загружаются отдельными функциями. |
| [`user-service · (*UserRepository).SetPlatformRole`](../user-service/internal/repository/user_repository.go#L346) | 17 | 9 | Проверка полномочий инициатора отделена от записи и аудита изменения роли. |
| [`user-service · mapServiceError`](../user-service/internal/api/handler/auth_handler.go#L181) | 17 | 3 | Упорядоченная таблица соответствий преобразует ошибки домена в HTTP-статусы. |
| [`observability-service · (*dockerMetrics).write`](../observability-service/container_metrics.go#L66) | 16 | 7 | Запись метрик одного контейнера и агрегация дискового ввода-вывода вынесены из опроса Docker. |
| [`inference-service · (*ContainerLimitsCollector).Collect`](../inference-service/internal/metrics/container_limits.go#L41) | 16 | 7 | Сбор метрик проекта и расчёт лимитов одного контейнера разделены. |
| [`inference-service · (*DeploymentManager).watch`](../inference-service/internal/manager/deployment.go#L86) | 16 | 10 | Подключение к потоку Docker и обработка события с обновлением курсора выделены отдельно. |
| [`model-service · (*ModelService).List`](../model-service/internal/service/pagination.go#L24) | 16 | 8 | Проверка параметров страницы и загрузка статусов развёртываний вынесены из списка моделей. |
| [`inference-service · (*ProxyManager).ServeHTTP`](../inference-service/internal/manager/proxy.go#L194) | 15 | 9 | Проверки допустимого хоста и Origin вынесены из маршрутизации. |
| [`inference-service · (*DeploymentsCollector).Collect`](../inference-service/internal/metrics/deployments.go#L43) | 14 | 10 | Запрос и чтение строк PostgreSQL отделены от проверки состояния контейнеров в Docker. |
| [`model-service · (*Store).Execute`](../model-service/internal/idempotency/store.go#L28) | 14 | 8 | Чтение и возврат сохранённого результата повторного запроса отделены от первого выполнения. |
| [`model-service/config · Load`](../model-service/internal/config/config.go#L27) | 14 | 10 | Чтение лимитов подключений PostgreSQL вынесено из общей конфигурации. |
| [`user-service · (*UserRepository).Delete`](../user-service/internal/repository/user_repository.go#L235) | 14 | 9 | Проверки последнего администратора и осиротевших проектов вынесены из удаления. |
| [`user-service · (*VerificationMailer).SendVerificationCode`](../user-service/internal/infrastructure/verification_mailer.go#L34) | 14 | 10 | Настройка TLS и аутентификации вынесена из отправки сообщения. |
| [`inference-service · (*DeploymentService).listDeployments`](../inference-service/internal/service/pagination.go#L46) | 13 | 6 | Проверка и нормализация параметров страницы отделены от запроса к репозиторию. |
| [`model-service · allowed`](../model-service/internal/api/auth.go#L99) | 13 | 6 | Проверка разрешения на действие отделена от проверки роли и принадлежности к проекту. |
| [`user-service · (*UserRepository).BootstrapAdmin`](../user-service/internal/repository/user_repository.go#L119) | 13 | 10 | Проверка возможности создать первого администратора и его создание выделены отдельно. |
| [`inference-service · (*DeploymentService).StartDeployment`](../inference-service/internal/service/deployment.go#L85) | 12 | 9 | Удаление несохранённого контейнера и запись неудачного старта вынесены в отдельные функции. |
| [`model-service · (*ModelService).Delete`](../model-service/internal/service/model_service.go#L148) | 12 | 9 | Проверка, блокирует ли конкретное развёртывание удаление модели, выделена отдельно. |
| [`model-service · (*ModelService).Update`](../model-service/internal/service/model_service.go#L111) | 12 | 10 | Проверка пустого обновления модели вынесена отдельно. |
| [`user-service · (*UserService).Login`](../user-service/internal/service/user_service.go#L157) | 12 | 8 | Обновление устаревшего хеша пароля вынесено из входа по паролю. |
| [`user-service · (*ProjectRepository).Create`](../user-service/internal/repository/project_repository.go#L40) | 12 | 9 | Преобразование ошибки уникальности имени проекта вынесено отдельно. |
| [`inference-service · ValidDNSLabel`](../inference-service/internal/domain/deployment.go#L88) | 11 | 8 | Проверка букв и цифр вынесена из общего правила DNS-метки. |
| [`inference-service · startDeploymentCommand`](../inference-service/internal/api/command.go#L14) | 11 | 9 | Разбор спецификации провайдера отделён от проверки идентификаторов и имени. |
| [`user-service · (*UserService).Register`](../user-service/internal/service/user_service.go#L100) | 11 | 8 | Проверка имени, логина и пароля вынесена отдельно. |
