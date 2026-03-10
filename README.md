# Botler 🤖

A smart Telegram scheduling bot integrated with Google Calendar and OneMap Singapore.

## Features
- Create, read, update, remove Google Calendar events
- Travel time calculation via OneMap routing
- Smart prep-time learning via ML weighted average
- APScheduler-based travel reminders

## Setup

1. Clone the repo
```
   git clone https://github.com/hieronymousvulgate/botler.git
   cd botler
```

2. Install dependencies
```
   pip install -r requirements.txt
```

3. Copy `.env.example` to `.env` and fill in your keys
```
   cp .env.example .env
```

4. Add your `credentials.json` from Google Cloud Console
   (Enable Google Calendar API → OAuth 2.0 Desktop App)

5. Run the bot
```
   python main.py
```

## Environment Variables
| Variable | Description |
|---|---|
| TELEGRAM_TOKEN | From @BotFather on Telegram |
| MY_TELEGRAM_ID | Your Telegram user ID |
| ONEMAP_EMAIL | Your OneMap registered email |
| ONEMAP_PASSWORD | Your OneMap password |
```

**Step 4 — Create `requirements.txt`:**
```
python-telegram-bot==20.7
google-auth-oauthlib
google-auth-httplib2
google-api-python-client
APScheduler
python-dotenv
requests

**Moving on..:**
This project was meant to be the fundamentals of botler, next versions will include actual apis that will support non-local usage, for personal uses, and potentially one version that will allow multi users. The issue about having multi users is garnering trust from our users due to botler's nature of handling private data.
