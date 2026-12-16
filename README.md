# T5G Field Support Team Utils

This repository contains utilities to help the SysDesEng Telco5G Field Support Team.

## telco5g-jira

This directory contains a script to parse an email that contains a Saleforce
Telco5G Open case report. After the script parses the email, it then parses a
Jira board for existing cases and reports on any new cases that need Jira cards
created based upon the case priority (Normal, High, and Urgent).

If desired, the script will also create the Jira cards for the new cases.

Link to script usage: [telco5g-jira.py readme](https://github.com/RHsyseng/t5g-field-support-team-utils/blob/main/telco5g-jira.py.md)

## Dashboard Development Setup

In the `dashboard` directory, you can use the `Dockerfile` and `docker-compose.yml` to
set up a development environment.

Note: If you are only interested in the frontend, you can comment out everything in
`docker-compose.yml` under the "Backend" header, except for the "volumes" section at
the bottom. In this use case, it may be helpful to populate the frontend with fake
data. See [Using fake data](#using-fake-data) for steps.

Prerequisites:

- [Podman](https://podman.io/get-started) or [Docker](https://docs.docker.com/engine/install/)
- [podman-compose](https://podman-desktop.io/docs/compose/setting-up-compose) or [docker-compose](https://docs.docker.com/compose/)

### Steps

1. If you are interested in setting up the backend services, copy `cfg/sample.env` into `cfg/local.env` and fill out with your details.

2. Run `cd dashboard` and `podman-compose up -d`

After it's built, you can access the dashboard at <localhost:8080/home>, and the Flower
frontend at <localhost:8000>.

The `docker-compose.yml` file creates a bind mount so that any changes you make locally will immediately be reflected inside of the container. For example, if you change some text inside of `dashboard/src/t5gweb/templates/ui/index.html`, it will immediately be visible at localhost:8080/home. This can be helpful when you are developing new features.

Another volume is created for `/srv/t5gweb/static/node_modules/`. Without this volume, the container will use your local node_modules folder, and you'll need to locally install npm packages. The volume uses the packages from the container, while still allowing you to make local changes elsewhere in the code.

If you want to add a new JS package, you'll need to add it to `package.json` and `package-lock.json` , which are located in `dashboard/src/t5gweb/static/`. Then you need to remove the relevant volume (`podman volume rm dashboard_dashboard-ui_<HASH>`) and rebuild the image.

### Using fake data

You can run the dashboard without Red Hat Portal or Jira API credentials by using fake data. The app then loads cases, cards, bugs, and issues from a JSON file instead of live APIs, and populates the frontend with this data.

1. Enable it

   In `cfg/local.env` (from `cfg/sample.env`), set:
   ```bash
   fake_data=true
   ```

2. Default data

   The repository includes `dashboard/src/data/fake_data.json`. With `fake_data=true`, the `init-cache` step (run automatically when you bring up the stack with `podman-compose up -d`) loads this file into Redis, and the dashboard uses it.

3. If the provided fake data is not satisfactory for your use case, you can regenerate fake data using our script:

   From the repository root:
   ```bash
   python bin/generate_fake_data.py [-n NUMBER_OF_CASES] [-o OUTPUT_PATH]
   ```
   - `-n` — number of fake cases to generate (default: 10).
   - `-o` — output JSON path (default: `dashboard/src/data/fake_data.json`).

   Example: generate 50 cases and overwrite the default file:
   ```bash
   python bin/generate_fake_data.py -n 50
   ```

4. Reload after regenerating
   After changing `fake_data.json`, load it into Redis by running the init-cache service once, e.g.:
   ```bash
   cd dashboard && podman-compose run --rm init-cache
   ```
   (With docker-compose, use `docker-compose` instead of `podman-compose`.)

### Using the AI Agent view

The AI Agent view (`/agent`) proxies requests to the t5g-field-agents API, configured with `AI_AGENTS_API_URL`.
The local dev stack already points it at `http://ai-agents:8081` and runs the database on `pgvector/pgvector:pg18-trixie`, because the agents store case embeddings in the dashboard database.

1. Start the dashboard first (`cd dashboard && podman-compose up -d`), which creates the `dashboard_default` network.
2. Start the t5g-field-agents stack, which joins `dashboard_default` and uses the dashboard's `postgresql` and `redis`.

Stop the agents stack before running `podman-compose down` here; otherwise the `dashboard_default` network is left behind because agents containers are still attached to it.
Without the agents stack the rest of the dashboard works as usual, and the AI Agent view reports the service as unavailable.

### LEVEL-4 customers

`level4_accounts` holds a JSON array of account numbers, e.g. `level4_accounts=["1234567"]`. Cases from these accounts:

- get the `LEVEL4` Jira label when their card is created,
- are left out of the new-card email and Slack notifications,
- are hidden from the table views (`/table/`, `/table/all`) unless you click "Show LEVEL4 Customers" (or add `?level4=show` to the URL).

Removing the `LEVEL4` label from a card in Jira turns it back into a normal card. Leaving the setting empty or unset turns the feature off everywhere: cards still labelled `LEVEL4` show in the tables again and the button is hidden. Removing only some accounts from the list keeps their existing cards hidden until the label is removed from them.

Cards created before an account was added to the list don't have the label. To label them, run this once from a dashboard container, after the cases cache has refreshed (account numbers missing from the cache, e.g. for cases closed before the upgrade, are fetched from the portal):

```bash
flask level4-backfill          # dry run: lists the cards that would be labelled
flask level4-backfill --apply  # adds the label in Jira (skipped when READ_ONLY=true)
```

### Status Summary

The expanded row of an escalated card in the table views (on the prio-list, potential escalation, on the daily list, or crit sit) shows the Jira "Status Summary" of the card, between the JIRA Issues and the Comments.
Users listed in `status_summary_editors` (a JSON array of email addresses, e.g. `status_summary_editors=["you@redhat.com"]`) get a textarea and a Publish button instead:

- Publish writes the text to Jira, ending with the line `*Last Update/Status Check*: {{YYYY-MM-DD}} Your Name`, which replaces the previous one.
- An empty Status Summary is pre-filled with the usual sections (Sponsor, Status, Goal Line, ...).
- Publishing is disabled when `READ_ONLY=true`.

Please see our [CONTRIBUTING.md](https://github.com/RHsyseng/t5g-field-support-team-utils/blob/main/CONTRIBUTING.md) for further development help.
## CI

This project has a CI that is triggered on every push.

Note: There are some environment variables which needed to be set in the GitLab:
Jira_Pass - The Jira details to Connect to the board
OCP_USER & OCP_PASS - Connection detilas to our LAB OCP
Offline_token - API token to connect to customer portal
