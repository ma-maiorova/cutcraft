# Проверка подготовки видео

Локальные прогоны 7 декабря 2026 года. Faster-whisper `large-v3-turbo` распознал речь двух англоязычных видео на CPU. Для интервью Штерна использован сохранённый `data/transcript.json`. Каждый каталог проверен Python-валидатором и JSON Schema Draft 2020-12.

| Видео | Длительность | Фрагменты | Кадры | Длительность демо-ролика |
|---|---:|---:|---:|---:|
| Интервью Бориса Штерна | 191,22 с | 24 | 29 | 21,89 с |
| Интервью Wikimania 2024 | 77,84 с | 9 | 15 | 21,70 с |
| Open Culture Voices | 133,17 с | 14 | 18 | 21,62 с |

Все 47 клипов содержат видео и звук. Максимальная разница между длительностью файла по ffprobe и интервалом сегмента составила 0,033 с. Из каждого каталога получены `report.html` и `short.demo.mp4` (1080 × 1920, со звуком). Агентные ответы в этих прогонах фиксированные. Проверка охватывает подготовку, передачу каталога и сборку видео. Точность распознавания речи и качество выбора сцен в этом прогоне не измерялись.

## Живой прогон

На каталоге Open Culture Voices обе роли использовали `nvidia/nemotron-3.5-super-vl:free`. Монтажёр составил план из трёх сцен, проверяющий принял все три с первого раза. Цикл занял 81,56 с. Затем штатный запуск собрал `short.mp4` длительностью 25,22 с, 1080 × 1920, со звуком. Это один прогон, который подтверждает работу сквозного сценария с новым источником.

```bash
.venv/bin/python scripts/demo.py --live --catalog data/prepared/open-culture-voices/catalog.json \
  --task 'Make a short explaining what Open Culture Voices is and why galleries, libraries, archives, and museums should share cultural heritage openly.'
```

## Открытые источники

- **Wikimania 2024, What would you do with Free Knowledge if you had superpowers?** Автор Zarah Ziadi (WMDE). Лицензия CC BY 4.0. [Источник и исходный файл](https://commons.wikimedia.org/wiki/File:Interview_at_Wikimania_2024_%E2%80%93_What_would_you_do_with_Free_Knowledge_if_you_had_superpowers%3F.webm), [лицензия](https://creativecommons.org/licenses/by/4.0/).
- **Open Culture Voices Vlog Series, Introduction.** Автор Creative Commons. Лицензия CC BY 3.0. [Источник и исходный файл](https://commons.wikimedia.org/wiki/File:Open_Culture_Voices_Vlog_Series_%22Introduction%22.webm), [лицензия](https://creativecommons.org/licenses/by/3.0/).

В демо-роликах исходник нарезан, добавлены заголовки и субтитры, кадр приведён к формату 9:16.

## Воспроизведение

Установите зависимости по [README проекта](../../../README.md#подготовить-каталог-из-своего-видео) и скачайте оригиналы по кнопке Original file на страницах Wikimedia Commons. Сохраните их в `media/wikimania-free-knowledge.webm` и `media/open-culture-voices.webm`.

```bash
.venv/bin/python scripts/ingest.py media/wikimania-free-knowledge.webm --language en
.venv/bin/python scripts/ingest.py media/open-culture-voices.webm --language en
.venv/bin/python scripts/ingest.py media/shtern_big_bang.mp4 --transcript data/transcript.json
```

Для интервью Штерна используется [исходник MVP](../../../data/SOURCE.md). Для любого подготовленного каталога можно повторить проверку. Например, для Open Culture Voices:

```bash
.venv/bin/python main.py --demo --catalog data/prepared/open-culture-voices/catalog.json --out output/ingest-demo
.venv/bin/python scripts/render_short.py --run output/ingest-demo --allow-demo
ffprobe -v error -show_entries stream=codec_type,width,height:format=duration output/ingest-demo/short.demo.mp4
```
