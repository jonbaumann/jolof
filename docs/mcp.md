# Jolof MCP server (prototype)

Lets AI apps such as Claude use Jolof, at `<site>/mcp`. Part of the app, not a
separate service. Off unless `MCP_BASE_URL` is set to the site's public address.

Tools, all read-only so far: `search_recipes`, `get_recipe`, `list_tags`,
`get_meal_plan`, `get_workspace` and `get_freezer`.

## How it works

- **Tools call the REST API's views in-process** (`api_client.py`), so
  permissions, validation and conflict rules are the API's. No HTTP involved.
- **Logging in is OAuth**, with Jolof as its own login server, using
  django-oauth-toolkit. The user logs in on Jolof's own page and clicks Allow.
- **Access needs an API permission.** The role is checked on every request.
- **Tokens:** access tokens last an hour. A connection ends after 30 days
  unused, when the password changes, when the account is deactivated, or when a
  refresh token is used twice. Only hashes are stored.
- **Which apps can connect:** those identified by a document on a host in
  `CIMD_ALLOWED_HOSTS`, currently only `claude.ai`. Open registration is off.
- API session tokens and browser logins don't work on `/mcp`, and MCP tokens
  don't work on the API.

## Code map

| Path | What it does |
|---|---|
| `main/mcp_server/tools.py` | The tools. |
| `main/mcp_server/api_client.py` | Calls API views in-process. |
| `main/mcp_server/oauth.py` | Who may connect, and what ends a connection. |
| `main/mcp_server/views.py`, `urls.py` | The endpoint, and the OAuth addresses. |
| `main/templates/oauth2_provider/authorize.html` | The consent page. |
| `OAUTH2_PROVIDER` in `jolof/settings/base.py` | OAuth settings. |

## Trying it locally

    python manage.py migrate
    MCP_BASE_URL=http://localhost:8000 python manage.py runserver
    claude mcp add --transport http jolof http://localhost:8000/mcp

Then run `/mcp` in Claude Code to log in.
