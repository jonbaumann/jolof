# Jolof MCP server

Lets AI agents such as Claude use Jolof, at `<site>/mcp`. Part of the app, not a
separate service. Off until `MCP_BASE_URL` is set to the site's public address and
the switch in Platform Settings is on.

Tools:

- **Reading:** `search_recipes`, `get_recipe`, `list_tags`, `get_meal_plan`,
  `get_workspace`, `get_freezer`.
- **Planner:** `plan_meal`, `move_meal`, `remove_meal`, and `add_to_` /
  `remove_from_` for `workspace` and `freezer`.
- **Recipes:** `set_favorite`, `import_recipe`, `add_recipe`, `update_recipe`.

## Rules for tools

- **No deleting recipes.** Recipe text comes from other websites and could hold
  instructions aimed at the AI, and a deleted recipe can't be brought back.
- **Nothing is overwritten by accident.** The API's 409s reach the model as
  errors, and it has to call again with `replace` or `swap`. `update_recipe`
  requires the `updated_at` last read.
- **Emptying a field is explicit**, through `clear`. A field left out is left alone.
- **Label each tool** with `read_tool` or `write_tool(overwrites=, web=)`. Apps
  use that to decide when to ask the user.

## How it works

- **Tools call the REST API's views in-process** (`api_client.py`), so
  permissions, validation and conflict rules are the API's. No HTTP involved.
- **Logging in is OAuth**, with Jolof as its own login server, using
  django-oauth-toolkit. The user logs in on Jolof's own page and clicks Allow.
- **Access needs an API permission.** The role is checked on every request.
- **Tokens:** access tokens last an hour. A connection ends after going
  unused for the idle timeout (Platform Settings, 30 days by default), when it's disconnected (Profile, or Platform Settings for anyone's),
  when the password changes, when the account is deactivated, or when a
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
| `main/mcp_server/connections.py` | The on/off check, and listing and ending connections. |
| `main/mcp_server/views.py`, `urls.py` | The endpoint, and the OAuth addresses. |
| `main/templates/oauth2_provider/authorize.html` | The consent page. |
| `OAUTH2_PROVIDER` in `jolof/settings/base.py` | OAuth settings. |

## Trying it locally

    python manage.py migrate
    MCP_BASE_URL=http://localhost:8000 python manage.py runserver
    # Turn on Platform Settings > MCP Server, then:
    claude mcp add --transport http jolof http://localhost:8000/mcp

Then run `/mcp` in Claude Code to log in.
