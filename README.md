# Bibliotype

**Find out your Reading DNA.** Upload your Goodreads or StoryGraph export and Bibliotype turns it into a dashboard of what, how and why you read.

**Try it at [bibliotype.app](https://bibliotype.app).** It's free, and you can use it without an account.

https://github.com/user-attachments/assets/41540178-f67a-4a48-9105-1a687f034c23

## What you get

- **A reader type**, scored from your genres, authors, book lengths, publication eras and reading pace.
- **A reading vibe**: a one-line portrait of your taste, written by an LLM.
- **Your stats**: books, pages, ratings, top genres and authors, fiction vs nonfiction, longest and shortest reads.
- **How you compare** with other Bibliotype readers and with global averages: book length, book age and reading pace.
- **Your most niche read**, a mainstream meter, and the books where your rating differs most from everyone else's.
- **Recommendations** from readers whose libraries look like yours.
- **A public profile** you can share, with downloadable share cards. You can make your profile private at any time.

Books are enriched in the background from Open Library and Google Books, so the dashboard keeps filling in after the first load.

## How it works

Django and Pandas analyse the CSV. A Celery worker syncs books to the shared catalogue and enriches them from Open Library and Google Books. An LLM (a [LiteLLM](https://github.com/BerriAI/litellm) fallback chain across free tiers, Gemini then Groq) writes the vibe. The full walkthrough is in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

**Stack:** Django 5.2, Python 3.13, Celery, PostgreSQL 15, Redis 7, Tailwind CSS 4, Alpine.js, Chart.js, PostHog.

## Running it locally

You need Docker and Docker Compose.

1. Clone the repo and create a `.env` in the project root. [`.env.example`](.env.example) lists every variable. The minimum is:

    ```env
    SECRET_KEY="generate-a-new-secret-key"
    POSTGRES_DB=bibliotype_db
    POSTGRES_USER=bibliotype_user
    POSTGRES_PASSWORD=yoursecurepassword123

    # At least one LLM key (both have free tiers)
    GEMINI_API_KEY="your-gemini-api-key"
    GROQ_API_KEY="your-groq-api-key"
    ```

2. Start everything (Postgres, Redis, Django and the Celery worker):

    ```bash
    docker-compose -f docker-compose.local.yml up --build -d
    ```

3. First run only: set up the database and load the book catalogue.

    ```bash
    docker-compose -f docker-compose.local.yml exec web poetry run python manage.py migrate
    docker-compose -f docker-compose.local.yml exec web poetry run python manage.py loaddata core/fixtures/full_initial_data.json
    docker-compose -f docker-compose.local.yml exec web poetry run python manage.py createsuperuser
    ```

The app runs at **http://127.0.0.1:8000**, and the admin at `/admin/`.

Run the tests with:

```bash
docker-compose -f docker-compose.local.yml exec web poetry run python manage.py test
```

## Deployment

Production is a single DigitalOcean droplet behind Cloudflare: Nginx in front of Gunicorn, with Django, the Celery worker, PostgreSQL and Redis in Docker Compose.

- The droplet, firewall and bootstrap are managed with Terraform in [`infra/`](infra/README.md). Host steps that aren't automated yet are in [`docs/runbooks/vps-hardening.md`](docs/runbooks/vps-hardening.md), and capacity guidance is in [`docs/SCALING.md`](docs/SCALING.md).
- Every merge to `main` deploys automatically once CI passes.
- Production secrets live on the server, not in the repo.
