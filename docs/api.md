# Jolof REST API (v1)

Read and write access to recipes and the meal planner, and read access to tags,
under `/api/v1/`.

The reference lives in the app: **API Reference** in the user menu
(`/api-reference/`, template `main/templates/main/api_reference.html`), for
anyone whose role has an API permission. It covers logging in, every endpoint,
the recipe filters, sorts and paging, and examples. The generated Swagger docs
are at `/api/v1/docs/`, and the OpenAPI schema at `/api/v1/schema/`.

When an endpoint, filter or sort changes, update the API Reference page with
it. `ApiReferenceTests` fails if an endpoint or sort key is missing from the
page.

## Write rules

- A view names its permission in `required_permission`: one code, or one per
  method with `read_write()`. Leaving one out refuses the request.
- Unknown and read-only fields are a 400, so a typo can't look like a save.
- Anything that would overwrite or remove something the client may not know
  about is a 409 (`exceptions.Conflict`) until it opts in: `replace`, `swap`,
  `force`, or `expected_updated_at` for edits.
- Deliberately left out: public sharing, managing tags themselves, image
  upload, and batch writes.
- `SessionTokenAuthentication` sets the audit log's actor, because the
  middleware only knows the browser session's user.

## Code map

| Path | What it does |
|---|---|
| `main/api/` | Views, serializers, auth, permissions, paging, error shape. |
| `main/api/authentication.py` | Session tokens: login, hashing, idle expiry, password-change revocation. |
| `main/api/recipe_writes.py` | Creating, changing and deleting recipes. |
| `main/recipe_query.py` | Recipe search, filtering and sorting, shared with the recipes page. |
| `main/planner.py` | Planner scoping, and the rules for planning, moving and adding, shared with the planner pages. |
| `main/scraping.py` | Reading recipes and pictures off web pages, shared with the import pages. |
| `main/tags.py` | Case-insensitive tag matching, shared with the recipe form and CSV import. |
| `ApiSession`, `ApiSettings` in `main/models.py` | The session tokens and the idle timeout setting. |
| `main/templates/main/api_reference.html` | The in-app API Reference page. |
