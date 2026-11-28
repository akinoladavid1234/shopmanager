# ShopManager - Small Business Daily OS on WhatsApp

Python + Flask, Supabase Postgres, Evolution API (WhatsApp Web),
Groq Whisper (voice notes), Paystack (payments), Render.

## 1. Set up Supabase

1. Create a project at supabase.com.
2. Open SQL Editor, paste all of supabase_schema.sql, click Run.
3. Go to Project Settings > API. Copy the Project URL into SUPABASE_URL
   and the service_role key into SUPABASE_KEY.

## 2. Deploy Evolution API on Render

Evolution API is the service that connects to WhatsApp Web. You deploy it
as its own Render service, separate from ShopManager.

Evolution API v2 needs a Postgres database to store the WhatsApp session.
Use a second Supabase project, or a Render Postgres database. Do not point
it at the ShopManager tables project, to keep things clean.

1. In Render click New > Web Service > Deploy an existing image from a registry.
2. Image URL: atendai/evolution-api:v2.1.1
   (Check the Evolution API docs for the newest v2 tag if this one is old.)
3. Instance type: Free is fine for testing. See the warning below.
4. Add these environment variables:

        SERVER_URL=https://your-evolution.onrender.com
        SERVER_PORT=8080
        AUTHENTICATION_API_KEY=make_up_a_long_random_key
        DATABASE_ENABLED=true
        DATABASE_PROVIDER=postgresql
        DATABASE_CONNECTION_URI=postgresql://user:password@host:5432/dbname
        DATABASE_SAVE_DATA_INSTANCE=true
        DATABASE_SAVE_DATA_NEW_MESSAGE=false
        DATABASE_SAVE_MESSAGE_UPDATE=false
        DATABASE_SAVE_DATA_CONTACTS=false
        DATABASE_SAVE_DATA_CHATS=false
        CACHE_REDIS_ENABLED=false
        CACHE_LOCAL_ENABLED=true
        DEL_INSTANCE=false

5. Deploy. When it is live, open https://your-evolution.onrender.com
   and you should see a welcome JSON message.
6. AUTHENTICATION_API_KEY is the value you put in EVOLUTION_API_KEY
   for ShopManager.

WARNING about Render free tier: free services sleep after 15 minutes of
no traffic and the first request after sleep is slow. Evolution must stay
awake to receive WhatsApp messages, so ping it every 10 minutes with
cron-job.org (free) using the URL:
    https://your-evolution.onrender.com
For real customers, upgrade the Evolution service to a paid instance.

## 3. Create the WhatsApp instance and scan the QR

Use a dedicated SIM and WhatsApp Business number for ShopManager.

Create the instance (run in a terminal, or use Postman):

    curl -X POST https://your-evolution.onrender.com/instance/create \
      -H "apikey: YOUR_EVOLUTION_API_KEY" \
      -H "Content-Type: application/json" \
      -d '{"instanceName":"shopmanager","qrcode":true,"integration":"WHATSAPP-BAILEYS"}'

Get the QR code:

    curl https://your-evolution.onrender.com/instance/connect/shopmanager \
      -H "apikey: YOUR_EVOLUTION_API_KEY"

The response has a base64 QR image. Easier option: open
https://your-evolution.onrender.com/manager in your browser, enter your
API key, open the shopmanager instance and scan the QR shown.

On the ShopManager phone: WhatsApp > Settings > Linked Devices >
Link a Device > scan the QR. You only do this once.

Check the connection:

    curl https://your-evolution.onrender.com/instance/connectionState/shopmanager \
      -H "apikey: YOUR_EVOLUTION_API_KEY"

It should return state "open".

## 4. Set the webhook to ShopManager

After you deploy ShopManager on Render (section 6), run:

    curl -X POST https://your-evolution.onrender.com/webhook/set/shopmanager \
      -H "apikey: YOUR_EVOLUTION_API_KEY" \
      -H "Content-Type: application/json" \
      -d '{"webhook":{"enabled":true,"url":"https://your-app.onrender.com/webhook/evolution","byEvents":false,"base64":true,"events":["MESSAGES_UPSERT"]}}'

Important: "base64": true makes Evolution include the voice note audio
inside the webhook itself. Audio links that WhatsApp gives out are
encrypted, so a plain download of that link cannot be played or
transcribed. The base64 setting solves this, and ShopManager also has a
fallback that asks Evolution to decrypt the media.

## 5. Other services

Groq: create a free key at console.groq.com and set GROQ_API_KEY.

Paystack:
1. Get your keys at dashboard.paystack.com > Settings > API Keys.
2. In Settings > API Keys and Webhooks set the Webhook URL to:
       https://your-app.onrender.com/paystack-webhook
3. The callback URL is sent automatically by the app:
       https://your-app.onrender.com/paystack-callback

## 6. Deploy ShopManager on Render

1. Push the project to GitHub.
2. Render > New > Web Service > connect the repo.
3. Runtime: Python 3.
4. Build command:  pip install -r requirements.txt
5. Start command:  gunicorn app:app --workers 1 --threads 4 --timeout 120
   (Use 1 worker so the scheduler runs only once.)
6. Add every variable from .env.example under Environment.
7. Set APP_URL to your Render URL.

## 7. Keep ShopManager awake (Render free tier)

Free services sleep. Create a free job at cron-job.org:
- URL: https://your-app.onrender.com/admin/ping
- Schedule: every 10 minutes

Backup for the 8pm reports: open
https://your-app.onrender.com/admin?password=YOUR_ADMIN_PASSWORD
and press [Send Daily Reports Now] if the scheduler was asleep.

## 8. Test it

Send these from any WhatsApp number to the ShopManager number:

    Add Shop Tunde Provision Store
    Add 20 Indomie buy 800 sell 1200
    Sold 2 Indomie
    Ada bought 2 Rice on credit 13000
    Ada paid 5000
    Owing
    Report
    Menu

## Environment variable summary

    EVOLUTION_API_URL, EVOLUTION_INSTANCE, EVOLUTION_API_KEY
    SUPABASE_URL, SUPABASE_KEY
    GROQ_API_KEY
    PAYSTACK_SECRET_KEY, PAYSTACK_PUBLIC_KEY
    ADMIN_PASSWORD, CRON_SECRET, APP_URL