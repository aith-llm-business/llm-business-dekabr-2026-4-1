# Программный интерфейс (API) Контур.Закупок

В [спецификации OpenAPI](openapi.json) описаны девять операций версии 1.0.0. Базовый адрес сервиса `https://api-zakupki.kontur.ru/`.

| Задача TenderChat | Метод | Что проверить |
| --- | --- | --- |
| Поиск закупок | `POST /external/v1/search` | Параметры отбора в схеме `ExternalApiSearchArgs` |
| Получение документов закупки | `GET /external/v1/purchases/{id}` | В схеме `ExternalApiPurchaseModel` поле `Docs` содержит список вложений или значение `null`. У каждого вложения предусмотрены поля `FileName` и `Url`. |
| Проверка лимитов | `GET /external/v1/limits` | Доступные лимиты по ключу подключения |

По [описанию тарифов](https://zakupki.kontur.ru/lp/api) для получения ссылок на документы нужен модификатор «Получение основной информации». Доступ команды к этому модулю и скачивание файлов пока не проверены.

## Источник и актуальность

Файл получен из [публичной копии](https://github.com/MissiaL/kontur-zakupki/blob/main/references/zakupki.external_api-api.json). Автор копии [указал](https://github.com/MissiaL/kontur-zakupki/blob/main/references/sources.md), что 19 октября 2026 года сверил её с экспортом с [портала разработчиков Контура](https://developer.kontur.ru/doc/zakupki.external_api). Контрольная сумма SHA-256 локального файла совпадает с опубликованной. Перед подключением следует сверить версию с порталом.
