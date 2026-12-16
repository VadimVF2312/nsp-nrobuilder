# Компоненты и лицензии

| Компонент | Где лежит | Лицензия | Исходники |
|---|---|---|---|
| hacBrewPack v3.05 | `bin/hacbrewpack.exe`, шаблоны NACP/NPDM | GPLv2 (`hacBrewPack-GPLv2.txt`) | https://github.com/The-4n/hacBrewPack |
| hactool / switch-tools (используются в hacBrewPack) | — | см. `hacBrewPack-hactool-LICENSE.txt`, `hacBrewPack-switch-tools-LICENSE.txt` | https://github.com/bbkp/hactool, https://github.com/switchbrew/switch-tools |
| HacBrewPackLZ v1.5.7 (консольный exe) | `bin/hacbrewpacklz.exe` | GPLv2 (`HacBrewPackLZ-GPLv2.txt`) | https://gitlab.com/ismaellozanoperezserrano/hacbrewpacklz (зеркало: https://github.com/illyasever-lol/HacBrewPackLZ-zh-CN) |
| nx-hbloader | `loader/` (основа) | ISC (`../loader/LICENSE.md`) | https://github.com/switchbrew/nx-hbloader |
| Forwarder-Mod (nx-hbloader-retroarch-forwarder-mod) | `loader/` (модификации) | см. `../loader/LICENSE.md` | https://github.com/Skywalker25/Forwarder-Mod, https://github.com/natinusala/nx-hbloader-retroarch-forwarder-mod |
| libnx | используется при сборке загрузчика | Apache-2.0 | https://github.com/switchbrew/libnx |
| nstool | `tools/nstool.exe` | см. лицензию проекта nstool | https://github.com/jakcron/nstool |
| NTON | источник шаблонов/идей | см. репозиторий NTON | — |

`prod.keys` и любые ключи Nintendo в комплект **не входят**. Пользователь получает их самостоятельно (например, через Lockpick_RCM) и несёт ответственность за соблюдение применимого законодательства.

Временный `keys.dat` с двумя ключами (`header_key`, `key_area_key_application_00`) создаётся только на время сборки в системной временной папке и удаляется вместе с ней.
