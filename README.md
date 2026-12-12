# NAS Inventory

Утилита сохраняет деревья файлов и каталогов NAS в приватном Git-репозитории. Снимки содержат имена и структуру каталогов. Содержимое файлов не читается. Для запуска нужны Linux, Python 3.11+ и Git.

## Развёртывание на Debian / Armbian

Команды выполняются из каталога исходников. Замените демонстрационные имена, адреса и пути к источникам своими значениями.

### Пользователь сервиса и NAS

```sh
sudo apt update
sudo apt install python3 git openssh-client cifs-utils ca-certificates
sudo useradd --system --user-group --create-home --home-dir /var/lib/nas-inventory-user --shell /usr/sbin/nologin nas-inventory
sudo install -d -m755 /etc/nas-inventory /mnt/nas/public
sudo install -o root -g root -m600 /dev/null /etc/nas-inventory/cifs.credentials
sudoedit /etc/nas-inventory/cifs.credentials
```

На NAS создайте отдельную учётную запись с правом чтения нужной SMB-папки. Запишите её реквизиты в `/etc/nas-inventory/cifs.credentials`:

```ini
username=inventory-reader
password=REPLACE_WITH_NAS_PASSWORD
```

Добавьте в `/etc/fstab` строку, заменив `nas.example.invalid` и `public`:

```fstab
//nas.example.invalid/public /mnt/nas/public cifs credentials=/etc/nas-inventory/cifs.credentials,uid=nas-inventory,gid=nas-inventory,file_mode=0400,dir_mode=0500,iocharset=utf8,ro,nosuid,nodev,noexec,_netdev,nofail,x-systemd.automount,x-systemd.mount-timeout=60s 0 0
```

```sh
sudo systemctl daemon-reload
sudo systemctl start mnt-nas-public.automount
sudo -u nas-inventory ls -la /mnt/nas/public
findmnt --mountpoint /mnt/nas/public -t cifs -o TARGET,FSTYPE
```

### Приватный репозиторий GitHub

Создайте приватный репозиторий `nas-inventory-data`, например с начальным README. Сгенерируйте отдельный SSH-ключ без парольной фразы для автоматического запуска. Приватный ключ хранится в домашнем каталоге пользователя сервиса.

```sh
sudo install -d -o nas-inventory -g nas-inventory -m700 /var/lib/nas-inventory-user/.ssh
sudo -u nas-inventory ssh-keygen -t ed25519 -N '' -f /var/lib/nas-inventory-user/.ssh/github-nas
sudo cat /var/lib/nas-inventory-user/.ssh/github-nas.pub
```

В настройках репозитория откройте **Deploy keys**, добавьте публичный ключ и отметьте **Allow write access**. [Инструкция GitHub](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/managing-deploy-keys)

Создайте `/var/lib/nas-inventory-user/.ssh/config`:

```sshconfig
Host github-nas
    HostName github.com
    HostKeyAlias github.com
    User git
    IdentityFile /var/lib/nas-inventory-user/.ssh/github-nas
    IdentitiesOnly yes
```

```sh
sudo chown nas-inventory:nas-inventory /var/lib/nas-inventory-user/.ssh/config
sudo chmod 600 /var/lib/nas-inventory-user/.ssh/config
sudo -u nas-inventory -H ssh -T github-nas
```

При первом подключении сравните отпечаток с опубликованным GitHub и подтвердите ключ только при совпадении. Успешная SSH-аутентификация на GitHub сообщает, что shell недоступен, и возвращает код 1. [Отпечатки GitHub](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)

```sh
sudo install -d -o nas-inventory -g nas-inventory -m750 /var/lib/nas-inventory
sudo -u nas-inventory -H git clone git@github-nas:EXAMPLE-OWNER/nas-inventory-data.git /var/lib/nas-inventory
sudo -u nas-inventory -H git -C /var/lib/nas-inventory config user.name 'NAS Inventory'
sudo -u nas-inventory -H git -C /var/lib/nas-inventory config user.email inventory@example.invalid
sudo -u nas-inventory -H git -C /var/lib/nas-inventory ls-remote origin HEAD
```

Утилите нужен эксклюзивный доступ к этому клону. Для ручной работы с историей используйте отдельный клон.

### Установка и проверка

```sh
sudo install -Dm644 inventory.py /opt/nas-inventory/inventory.py
sudo install -m644 config.example.toml /etc/nas-inventory/config.toml
sudo install -m644 systemd/nas-inventory.service systemd/nas-inventory.timer /etc/systemd/system/
sudoedit /etc/nas-inventory/config.toml
sudo systemctl daemon-reload
sudo systemctl start nas-inventory.service
sudo journalctl -u nas-inventory.service -n 100 --no-pager
sudo -u nas-inventory -H git -C /var/lib/nas-inventory log -1 --stat
```

В конфигурации укажите абсолютные пути `repository` и `mount`. В секциях `[[sources]]` задайте `directory` относительно точки монтирования. Если `snapshot` опущен, для `Movies/Archive` получится `Archive.txt`. Имена снимков должны быть уникальными. Таймауты Git задаются в секундах.

На GitHub проверьте снимки и `summary_log.txt` в одном коммите. Повторите ручной запуск без изменений и убедитесь, что SHA остался прежним. Добавьте тестовый файл на NAS через отдельную учётную запись с правом записи, снова запустите сервис и проверьте новый коммит. Для проверки отсутствия CIFS остановите сначала automount, затем mount. Запуск сервиса должен сообщить об ошибке и сохранить предыдущий SHA. После проверки восстановите automount.

```sh
sudo systemctl stop mnt-nas-public.automount
sudo systemctl stop mnt-nas-public.mount
sudo systemctl start nas-inventory.service
sudo journalctl -u nas-inventory.service -n 30 --no-pager
sudo systemctl start mnt-nas-public.automount
sudo systemctl enable --now nas-inventory.timer
systemctl list-timers nas-inventory.timer
```

Таймер запускает сервис ежедневно в 04:00 по локальному времени и выполняет пропущенный запуск. Полный цикл ограничен 30 минутами, остановка сервиса занимает до 30 секунд.

### Обновление установленной версии

Остановите таймер и дождитесь завершения активного запуска. Из новой версии установите `inventory.py` и основные unit-файлы командами выше. Если подключены уведомления, также обновите `notify.sh` и файлы systemd для уведомлений. Сравните пример с действующим `config.toml` и переносите нужные настройки вручную. Сохраните существующие конфигурацию, клон данных, SSH-ключи и файлы учётных данных. Выполните `sudo systemctl daemon-reload`, проверьте ручной запуск и снова запустите таймер.

## Опциональные почтовые уведомления

```sh
sudo apt install msmtp apparmor-utils
```

**Если msmtp уже настроен для root**, используйте существующий `/root/.msmtprc` с аккаунтом `default`. Сохраните файл при подключении уведомлений и при обновлении приложения. Если тестовое письмо проходит, действующие правила AppArmor подходят.

**При первой настройке** создайте файл из примера. Команда создаёт его с правами `600` и отказывает, если файл уже существует. В этом случае используйте сценарий для настроенного клиента.

```sh
sudo sh -c 'umask 077; set -C; cat "$1" > /root/.msmtprc' sh examples/msmtprc.example &&
  sudoedit /root/.msmtprc
```

В `/root/.msmtprc` укажите адрес отправителя Gmail в `from` и `user`, а в `password` подставьте пароль приложения Google. Чтобы создать его, включите двухэтапную аутентификацию и откройте страницу паролей приложений. Пример использует `smtp.gmail.com:465` с TLS с начала соединения. [Пароли приложений Google](https://support.google.com/accounts/answer/185833) · [Настройки Gmail SMTP](https://support.google.com/mail/answer/7126229)

Подготовьте `notifications.env` перед редактированием. Команда сохраняет содержимое существующего файла и устанавливает владельца `root:root` и права `0600`.

```sh
sudo sh -c 'umask 077; touch "$1" && chown root:root "$1" && chmod 0600 "$1"' sh /etc/nas-inventory/notifications.env &&
  sudoedit /etc/nas-inventory/notifications.env
```

Задайте строку `NAS_INVENTORY_MAIL_TO=recipient@example.invalid` и замените демонстрационный адрес. Отправка выполняется от root. Пользователь NAS Inventory не читает `/root/.msmtprc`.

При включённом AppArmor оставьте профиль msmtp в режиме enforce. Если после тестового письма журнал ядра показывает `DENIED` для `/root/.msmtprc`, добавьте правило `/root/.msmtprc r,` в `/etc/apparmor.d/local/usr.bin.msmtp`. Проверьте, что профиль `/etc/apparmor.d/usr.bin.msmtp` включает этот локальный файл, затем обновите профиль командой `sudo apparmor_parser -r /etc/apparmor.d/usr.bin.msmtp`.

```sh
printf 'To: recipient@example.invalid\nSubject: NAS Inventory test\n\nSMTP test\n' |
  sudo /usr/bin/msmtp -C /root/.msmtprc -- recipient@example.invalid
```

После тестового письма подключите уведомления:

```sh
sudo install -Dm755 scripts/notify.sh /opt/nas-inventory/notify.sh
sudo install -m644 systemd/nas-inventory-notify@.service /etc/systemd/system/
sudo install -Dm644 systemd/notifications.conf /etc/systemd/system/nas-inventory.service.d/notifications.conf
sudo systemctl daemon-reload
```

Drop-in запускает отдельные экземпляры для успеха и ошибки. Каждый экземпляр читает журнал только своего вызова. Проверьте три сценария:

1. Запустите сервис с доступным NAS и порогами выше текущих значений. При успехе без предупреждений письма нет.
2. Повторите проверку с остановленным CIFS из инструкции выше. Должно прийти письмо с темой `NAS Inventory: ERROR`. Восстановите automount.
3. Временно установите `commits = 1` в `[limits]` и запустите сервис при доступном NAS. При наличии коммита придёт письмо с темой `NAS Inventory: WARNING`. Верните прежний порог.

Если журнал не удалось прочитать после сбоя сервиса, аварийное письмо содержит имя устройства, результат и идентификатор запуска с отметкой о недоступности журнала. Ошибки доставки видны в журналах `nas-inventory-notify@success.service` и `nas-inventory-notify@failure.service`. Если интернет недоступен, письмо может не дойти.


## Ручной запуск и журнал

```sh
sudo systemctl start nas-inventory.service
journalctl -u nas-inventory.service -n 100 --no-pager
systemctl list-timers nas-inventory.timer
```

Ручной запуск через systemd использует те же ограничения времени, что и таймер. Для диагностики можно вызвать скрипт напрямую с `--config /путь/к/config.toml`. Ошибки и превышение порогов доступны в журнале сервиса.

## Снимки и восстановление

Корень источника виден в дереве. Счётчик каталогов включает только вложенные каталоги. Символические ссылки отображаются как отдельные элементы в группе файлов и учитываются в счётчике файлов. Если сканирование завершается ошибкой, предыдущие снимки и отчёт сохраняются.

Один коммит содержит все изменившиеся снимки и актуальный `summary_log.txt`. При ошибке push коммит остаётся локально. Следующий успешный цикл сканирования повторяет push даже при неизменном дереве. При расхождении с GitHub устраните конфликт вручную. Пороги хранения влияют только на предупреждения.

Для нового снимка выберите свободное имя в корне клона. Утилита обновляет существующий файл только при наличии соответствующего коммита инвентаризации в истории. Атрибуты Git, преобразующие содержимое снимков или отчёта, приводят к ошибке до публикации.

Git фиксирует весь набор снимков атомарно. Если процесс остановился во время обновления рабочей копии, её файлы могут временно соответствовать разным коммитам. Следующий запуск сначала заканчивает публикацию по данным в `.git`. Для чтения согласованного снимка в этот период используйте историю Git.

Перед запуском Git утилита проверяет отсутствие блокировок для предстоящего обновления ветки, ссылки `origin` или индекса и записывает их имена в журнал. Это позволяет восстановиться после жёсткого прерывания даже в процессе создания Git-блокировки. Механизм рассчитан на эксклюзивный доступ к клону. При обнаружении блокировки вне журнала или подмены зарегистрированного файла утилита останавливается с ошибкой. Проверьте причину перед повторным запуском.

Пример просмотра истории и извлечения снимка в отдельный файл:

```sh
git -C /var/lib/nas-inventory log -- Movies.txt summary_log.txt
git -C /var/lib/nas-inventory show HEAD~1:Movies.txt > Movies.recovered.txt
```

Сканирование читает живое дерево NAS. Если файлы меняются во время обхода, результат отражает состояние каталогов в момент их чтения.

### Диагностика кодировки CIFS

При предупреждении о кодировке или подозрительном имени проверьте `iocharset=utf8` в `/etc/fstab`. После изменения остановите automount и CIFS-монтирование, выполните `sudo systemctl daemon-reload` и снова запустите automount. Несовместимая кодировка, явно указанная ядром, и неоднозначные дубликаты прерывают сканирование до публикации.

Символ замены Unicode и два или более вопросительных знака подряд могут быть частью настоящего имени. При подтверждённом UTF-8 они записываются с уровнем `INFO`. При неизвестной кодировке эти признаки дают `WARNING`. Некорректно декодированные байты дают `WARNING` и при подтверждённом UTF-8. Утилита ограничивает количество однотипных сообщений. Обнаружить все потери имён невозможно, поскольку CIFS-клиент может вообще не передать часть записей приложению.

## Тесты

```sh
python -m unittest discover -s tests -v
```

Для проверки доставки через настоящий `msmtp` соберите отдельный тестовый образ и запустите его без внешней сети:

```sh
docker build -f tests/Dockerfile.smtp -t nas-inventory-smtp-test .
docker run --rm --network none nas-inventory-smtp-test
```

Тест проверяет адрес получателя, тему и кириллицу в письме, принятом локальным SMTP-приёмником. Для сборки образа нужен доступ к репозиторию пакетов Debian. Тест использует демонстрационные адреса и не требует почтовых учётных данных.

Тесты используют временные каталоги и локальный bare-репозиторий. Ошибки CIFS и таймауты моделируются без сетевых подключений. Для проверки отказа от некорректного монтирования через `/proc` нужен Linux, для создания символических ссылок нужны соответствующие разрешения ОС. Тест SIGKILL в момент создания блокировки или записи индекса дополнительно использует компилятор `cc` на Linux.
