# Совместимость Host-Caster

Исследован открытый репозиторий https://github.com/eliautobot/host-caster, commit `70fbc24352ec896b5facdbce4dc7c39da4241beb`, 3 декабря 2026 года.

| Вопрос | Подтверждение в исходниках |
|---|---|
| Какие поля читаются? | `app/src/core/context/rss.ts`: title, link, pubDate/published/updated/dc:date; имя источника — channel/title |
| description/content передаются ведущим? | Нет, парсер не читает их. Поэтому основная интеграционная лента — hostcaster.xml |
| GUID используется? | Нет: внутренний ID Host-Caster — хэш link или title. Движок всё равно формирует стандартный GUID |
| Максимальная длина? | В parseFeed явного лимита или slice для title нет. Это не гарантия всех внутренних лимитов hosted-версии/модели |
| HTML? | CDATA и entities декодируются, теги удаляются, пробелы схлопываются. Наши заголовки — plain text |
| Число лент/записей? | `sources.ts/getNews`: первые 6 лент, первые 6 записей каждой, после объединения и dedupe — первые 10 |
| Обновление? | Кэш 30 минут; `fresh` сбрасывает TTL. Это обновление по запросу приложения, не постоянный фоновый опрос |
| Ограничение ответа? | `server/src/routes/fetch.js`: 3 MB, 15 секунд; прямой fetch приложения — 12 секунд |
| Что получает AI? | `radio/prompt.ts`: h.title в NEWS HEADLINE, просьба говорить 1–2 предложениями и не добавлять неподтверждённые детали |
| Дополнительное исследование | `agent/brief.ts`: для исследовательской очереди берутся только первые 2 новости, title передаётся в known |

Ссылки на код: [RSS parser](https://github.com/eliautobot/host-caster/blob/70fbc24352ec896b5facdbce4dc7c39da4241beb/app/src/core/context/rss.ts), [getNews](https://github.com/eliautobot/host-caster/blob/70fbc24352ec896b5facdbce4dc7c39da4241beb/app/src/core/context/sources.ts), [prompt](https://github.com/eliautobot/host-caster/blob/70fbc24352ec896b5facdbce4dc7c39da4241beb/app/src/core/radio/prompt.ts), [fetch route](https://github.com/eliautobot/host-caster/blob/70fbc24352ec896b5facdbce4dc7c39da4241beb/server/src/routes/fetch.js).

## Проверка длины

`compatibility-test.xml` содержит 5 явно помеченных синтетических записей с заголовками ровно 120, 250, 500, 1000 и 2000 символов. Он генерируется отдельно и никогда не включается в рабочие ленты. Проверку парсером исходного проекта и наблюдения в hosted UI см. в REPORT.md.

Для ручной проверки создайте временную станцию, добавьте тестовый RSS, откройте Settings → What your hosts can see → Refresh и сравните последние слова каждой записи. Затем удалите тестовую ленту до эфира. Успешный парсинг не гарантирует, что AI произнесёт все предложения. Версия приложения на host-caster.com может отличаться от открытого commit.
