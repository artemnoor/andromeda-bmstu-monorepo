# Андромеда — проектирование сетевых приложений

Прищенко Артём, ИБМ3-54Б · МГТУ им. Н. Э. Баумана · 2026

Учебный модуль на данных и визуальной системе [актуальной «Андромеды»](https://github.com/artemnoor/andromeda-bmstu-monorepo/tree/baaec235ec2a52e92f7fed7ac446ccd3d87878d7). Каталог использует пять направлений из проверочного набора проекта. Для лабораторных показов создан локальный Node.js API с CRUD и JSON-хранилищем. Его маршруты относятся к учебному модулю.

| Работа | Отчёт | Ветка |
| --- | --- | --- |
| 1. HTML и CSS | [PDF](reports/lab-01.pdf) | [lab-01-html-css-calculator](https://github.com/artemnoor/Labilabilabi/tree/lab-01-html-css-calculator) |
| 2. JavaScript и операция Δ | [PDF](reports/lab-02.pdf) | [lab-02-javascript-calculator](https://github.com/artemnoor/Labilabilabi/tree/lab-02-javascript-calculator) |
| 3. Каталог на mock-данных | [PDF](reports/lab-03.pdf) | [lab-03-mock-catalog](https://github.com/artemnoor/Labilabilabi/tree/lab-03-mock-catalog) |
| 4. Node.js, JSON и Postman | [PDF](reports/lab-04.pdf) | [lab-04-node-rest-api](https://github.com/artemnoor/Labilabilabi/tree/lab-04-node-rest-api) |
| 5. XHR и CORS | [PDF](reports/lab-05.pdf) | [lab-05-xhr](https://github.com/artemnoor/Labilabilabi/tree/lab-05-xhr) |
| 6. Fetch и бандл | [PDF](reports/lab-06.pdf) | [lab-06-fetch-bundle](https://github.com/artemnoor/Labilabilabi/tree/lab-06-fetch-bundle) |
| ДЗ. Коллекции и three.js | [PDF](reports/homework.pdf) | [homework-collections-threejs](https://github.com/artemnoor/Labilabilabi/tree/homework-collections-threejs) |

## Запуск из полного комплекта

Требуется Node.js 22+.

```sh
npm ci
npm run web:calculator
```

Калькулятор открывается на http://127.0.0.1:8081. Для каталога ЛР № 3 и ДЗ выполните `npm run build:mock` и `npm run web:mock`. Адреса — http://127.0.0.1:8083 и http://127.0.0.1:8083/?hw=1 соответственно.

Для ЛР № 4 запустите `npm run api` в отдельном терминале и импортируйте [коллекцию](andromeda.postman_collection.json) в Postman. Воспроизводимый прогон:

```sh
npm exec --yes --package=newman -- newman run andromeda.postman_collection.json
```

Для ЛР № 5 оставьте API на порту 8084 и запустите `npm run web:xhr` на 8085. Для демонстрации браузерной блокировки начните с обычного запуска API. Затем можно либо показать разрешение через расширение CORS Unblock по методичке, либо перезапустить API с разрешённым источником.

```sh
ALLOW_ORIGIN=http://127.0.0.1:8085 npm run api
```

В PowerShell перед запуском API используйте `$env:ALLOW_ORIGIN = 'http://127.0.0.1:8085'`.

Для ЛР № 6 выполните `npm run build`, запустите API и откройте http://127.0.0.1:8084. Сбросить рабочие данные можно, удалив `.runtime/programs.json` после остановки API.

В [протоколе Newman](evidence/newman.txt) сохранён реальный прогон Postman-коллекции. [Протокол Chromium](evidence/browser-checks.json) фиксирует клиентские проверки. Вариант ДЗ третьего уровня выбран как 3.1, поскольку группа ИБМ3-54Б отсутствует в таблице распределения.
