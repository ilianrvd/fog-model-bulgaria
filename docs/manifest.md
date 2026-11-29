# `manifest.json` — манифест за портала

Публикува се в Pages: https://ilianrvd.github.io/fog-model-bulgaria/manifest.json. Формат `portal.manifest/1.0`, описан в [ilianrvd.github.io/docs/manifest.md](https://github.com/ilianrvd/ilianrvd.github.io/blob/main/docs/manifest.md). От него порталът и проверката на час (`health.json`) четат свежестта.

Личен проект, не е официален продукт на сертифициран доставчик.

Пише се от `manifest_json.py` след `run_operational.py` и влиза в същия commit като `docs/data/fog.json`. Стъпката не проваля пускането. Ако `fog.json` липсва или няма `created`, манифест не се пише и остава предишният.

| Поле | Откъде |
|---|---|
| `cadence_min`, `daily_at_utc` | 1440 и `"18:15"` (cron-job.org пуска модела в 18:15 UTC). |
| `run.init` | `init` от `fog.json`. |
| `products[0].generated_at` | `created` от `fog.json`. |
| `products[0].data_time` | `init` от `fog.json`. |
| `products[0].airports_ok`, `airports_error` | Летищата без и с `error` в `fog.json`. |
