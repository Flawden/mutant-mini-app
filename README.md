# МУТАНТ — Telegram Mini App

Одна HTML-страница. Без сборки, без бэкенда, без зависимостей.

## Что уже интегрировано

- **Оболочка Mini App**: `ready()`, `expand()`, высота через `viewportStableHeight`, safe-area, отключение вертикальных свайпов, цвет хедера/фона/нижней панели.
- **Haptic feedback**: лёгкий удар на яблоко, средний на мутацию, `success` на шаринг, `error` на смерть.
- **Рекорд в Telegram CloudStorage** — синхронизируется между устройствами, плюс локальный `localStorage`.
- **Кнопка «Бросить вызов»** — текст со счётом/длиной/мутациями и ссылкой на игру через `t.me/share/url`; вне Telegram fallback на Web Share / буфер обмена.
- **Аналитика-заглушка**: события `open`, `start`, `game_over`, `share` копятся в `window.__events`; можно отправлять на свой endpoint через `CFG.analyticsUrl`.
- **Дуговой свайп**: один непрерывный жест может дать два поворота (дуга вниз-влево = разворот). Обычный свайп работает как раньше.
- **Челлендж дня**: сид от даты `YYYY-MM-DD` — одинаковое поле для всех, личный рекорд дня хранится отдельно.
- Сама игра: змейка, 10 мутаций, звук, рекорд, пауза, свайпы, дуга и D-pad.

**Живая версия:** https://flawden.github.io/mutant-mini-app/ · бот: `t.me/MutantAppBot/mutant_game`

## Проверить на компьютере

Открой `index.html` двойным кликом. Вне Telegram игра работает как обычная веб-игра, а Telegram-фичи молча отключаются. Для «телефонного» вида — DevTools → Toggle device toolbar.

## Выложить за 5 минут

Нужен **HTTPS**: `file://` и `localhost` внутри Telegram не откроются.

### Вариант А — Netlify Drop (быстрее всего)

1. Открой https://app.netlify.com/drop
2. Перетащи папку `mutant-mini-app`
3. Получи HTTPS-ссылку вида `https://xxxx.netlify.app`

### Вариант Б — GitHub Pages

1. Создай репозиторий и залей папку.
2. Settings → Pages → Deploy from branch → `main` / root.
3. Ссылка: `https://username.github.io/repo/`

### Вариант В — туннель для быстрого теста (нужен Node)

```bash
npx serve mutant-mini-app -l 8080
# в другом терминале
cloudflared tunnel --url http://localhost:8080
```

Берёшь HTTPS-ссылку из вывода `cloudflared`.

## Подключить к Telegram (BotFather, 5 минут)

1. Открой `@BotFather` → `/newbot`, если бота ещё нет.
2. `/newapp` → выбери бота → название «МУТАНТ» → описание → иконку можно пропустить.
3. **Web App URL** → вставь HTTPS-ссылку из шага выше.
4. **Short name** → например `mutant`.
5. Получишь ссылку `https://t.me/твой_бот/mutant` — открывай с телефона.
6. Чтобы игра висела в меню бота: `/mybots` → бот → Bot Settings → Menu Button → Configure Menu Button → URL.

После публикации открой `index.html`, в `CFG.appUrl` вставь финальную ссылку `https://t.me/твой_бот/mutant`, затем задеплой файл заново (в Netlify просто перетащи папку ещё раз).

## Что дальше

- Telegram Stars / реклама.
- Глобальный лидерборд — CloudStorage общий только для аккаунта, для мира нужен маленький бэкенд.
- A/B тесты сложности и мутаций через `CFG.analyticsUrl`.
- Вызов другу по ссылке (`startapp` с параметром «побей мой счёт»).

## Важное

- Звук включается после первого тапа — политика браузеров. Mute в HUD.
- Имя файла `index.html` обязательно для хостингов.
- CloudStorage: до 1024 ключей по 4096 байт — рекорду хватает с запасом.
