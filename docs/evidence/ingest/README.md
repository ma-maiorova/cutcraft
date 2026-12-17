# Подготовка записей для студии

В таблице приведены исходные каталоги до добавления непрерывных интервалов. Кадры и реплики, доступные только при просмотре исходника в плеере, в подсчёт не входят.

| Запись | Длительность | Фрагменты | Кадры |
|---|---:|---:|---:|
| [Интервью Бориса Штерна](../../../data/SOURCE.md) | 191,22 с | 15 | 18 |
| [Open Culture Voices](../../../data/sources/open-culture-voices/source-manifest.json) | 133,17 с | 9 | 12 |
| [Интервью с Ольгой Дворецковой](../../../data/sources/ryazan-post/source-manifest.json) | 150 с | 17 | 21 |

При сборке студии `scripts/build_studio.py` сверяет исходные файлы и расшифровки по SHA-256. Для каждого нового задания монтажёр выбирает сцены заново.

## Проверка загрузки

При загрузке копии библиотечной записи студия сверяет хеш файла и использует подготовленные материалы. Для нового видео сервер приводит запись к MP4, распознаёт речь и извлекает кадры. Студия работает с исходным видео без промежуточных клипов.

Для проверки этого пути использовали интервью Wikimania продолжительностью 77,84 секунды. После распознавания речи с помощью Whisper `base` программа выделила десять фрагментов. На фиксированных ответах агентов FFmpeg собрал ролик длиной 15,55 секунды с видео H.264 и звуком AAC. Качество работы моделей оценивали отдельно в [экспериментах](../../EXPERIMENT_RESULTS.md).

## Источники и условия использования

- **Wikimania 2024, What would you do with Free Knowledge if you had superpowers?** Автор Zarah Ziadi (WMDE). Лицензия CC BY 4.0. [Источник и исходный файл](https://commons.wikimedia.org/wiki/File:Interview_at_Wikimania_2024_%E2%80%93_What_would_you_do_with_Free_Knowledge_if_you_had_superpowers%3F.webm), [лицензия](https://creativecommons.org/licenses/by/4.0/).
- **Open Culture Voices Vlog Series, Introduction.** Автор Creative Commons. Лицензия CC BY 3.0. [Источник и исходный файл](https://commons.wikimedia.org/wiki/File:Open_Culture_Voices_Vlog_Series_%22Introduction%22.webm), [лицензия](https://creativecommons.org/licenses/by/3.0/).
- [Интервью с Ольгой Дворецковой](https://commons.wikimedia.org/wiki/File:Интервью_с_Ольгой_Дворецковой.ogv) — телекомпания «Город», первые 150 секунд, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).

Для проверки из записей извлекли кадры и распознали речь. Выбранные отрывки привели к формату 9:16 и добавили субтитры.
