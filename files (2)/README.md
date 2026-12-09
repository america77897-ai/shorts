---
title: Shorts Maker
emoji: 🎬
colorFrom: red
colorTo: pink
sdk: docker
app_port: 8080
pinned: false
---

Shorts Maker: загрузи видео или вставь ссылку — получи вертикальные шорты с субтитрами.

- Источники: файл, прямая ссылка на видео, YouTube (если YouTube не блокирует сервер)
- Автопоиск удачных моментов по речи, субтитры (faster-whisper), экспорт MP4 9:16
- Переменные окружения: `MAX_MINUTES` (сколько минут видео анализировать, по умолчанию 8), `WHISPER_MODEL` (по умолчанию `tiny`)
