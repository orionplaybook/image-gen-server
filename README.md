# image-gen-server

> **Vibe-coded by [Gérard Métrailler](https://www.orionplaybook.com) with Claude Opus 5.5 (Anthropic)** · [www.orionplaybook.com](https://www.orionplaybook.com)

> **⚠️ Disclaimer:** this software is provided **as is**, without warranty of any kind: no guarantee that it is useful, correct or fit for any purpose, and **no support** is offered. Benchmark figures are indicative only. Use it at your own risk. See [LICENSE](LICENSE).

Local image generation and editing for Apple Silicon Macs. One small background service that gives
your programs and agents:

- an **OpenAI-style API** (`/v1/images/generations`, `/v1/images/edits`), for programs that already
  speak it;
- **MCP tools** (`/mcp`), for agents: make an image, change or enlarge one, collect a slow one;
- a **command line**, `imagectl`.

Nothing leaves the Mac. There is no desktop app, and no model sits in memory while nobody asks for
an image: the model is read when a request arrives and dropped when the image is done, and the
process that ran it ends after five idle minutes. Images are drawn by
[mflux](https://github.com/mflux-community/mflux) on MLX.

## Choose your models

| Name | Good at | Edits | Time* | Free memory needed | Disk | Licence |
|---|---|---|---|---|---|---|
| `z-image` (default) | photographs, short words in a picture | no | 30 s | 13 GB | 11 GB | Apache-2.0 |
| `klein` | speed and drafts; weak at words | **yes** (19 s) | 10 s | 11.5 GB | 8.6 GB | Apache-2.0 |
| `ernie` | infographics, diagrams, posters with more text | no | 50 s | 14.5 GB | 9.5 GB | Apache-2.0 |
| `z-image-small` (off) | as `z-image`, but words come out worse | no | 27 s | 11.5 GB | 8.4 GB | Apache-2.0 |
| `upscaler` (off) | enlarges and sharpens a picture, 2x or more | no | 20 s per megapixel of the result | 12 GB up to 2048x2048, 15 GB for 3072x3072 | 7.3 GB | Apache-2.0 |
| FLUX 3 klein (not set up) | careful edits, text | yes (80 s) | 35 s | 12 GB | 7.6 GB | **limited**, see below |

\* One 1024x1024 picture, unless it says otherwise; a rough guide, as it depends on the Mac. The memory includes 3 GB that stay free for other programs.

The first three are installed unless you say otherwise. To choose, create `config.local.toml` next to
`config.toml` before installing (or later, followed by `./imagectl upgrade`). For example, only `klein`:

```toml
[images]
default = "klein"

[models.z-image]
enabled = false
[models.ernie]
enabled = false

[aliases]                  # names other programs use; they must point at a model you have
auto = "klein"
"gpt-image-1" = "klein"
"gpt-image-1-mini" = "klein"
"gpt-image-1.5" = "klein"
"gpt-image-2" = "klein"
"dall-e-3" = "klein"
```

Keep one model that edits, or editing is not available. `enabled = true` under
`[models.z-image-small]` or `[models.upscaler]` adds those, as does `./imagectl models add upscaler`, or Add in the
Models tab of the Orion Playbook Toolkit. Restart the server afterwards.

**FLUX 3 klein** is left out because of its
[licence](https://huggingface.co/black-forest-labs/flux-3-image-klein/blob/main/LICENSE.md): commercial
use of its images is allowed only below US$5 million of gross yearly revenue, affiliates included, and
with conditions. Read it first. To add it anyway:

```toml
[models.flux3]
repo = "mflux-community/flux-3-image-klein-mflux-q6"
family = "flux3-image-klein"
memory_gb = 9
only_by_name = true        # the server never picks or suggests it
notes = "Only when the user asks for flux3 by name. Commercial use is limited by its licence."
```

Any other [mflux](https://huggingface.co/mflux-community) version of these models works the same way:
a `[models.NAME]` table with `repo`, `family` (`z-image-turbo`, `flux2-klein-4b`, `ernie-image-turbo`
or `flux3-image-klein`) and `memory_gb`, the most it uses. Agents choose by the `notes`.

`imagectl` can also do it for you:

```bash
./imagectl models discover                  # what this server can run, with sizes and licences
./imagectl models discover --search ming    # by name, also what it cannot run yet
./imagectl models add NAME REPO             # download and pin it, then write it to config.local.toml
./imagectl models remove NAME               # take it out and delete its files; asks first
./imagectl models unload NAME               # give its memory back now; the next request loads it
./imagectl models default NAME              # use it when no model is named; --for edit: for edits only
./imagectl models rename NAME NEW           # another name for a model you added
./imagectl models clean                     # delete the downloads no model uses; asks first
```

A default model is never removed: choose another default first. Restart to use a change.

## Install

Needs an Apple Silicon Mac, about 4 GB of disk plus the models above, and the free memory listed there
while an image is being made. No admin rights; everything but the models stays in this folder.

```bash
scripts/install.sh
```

This installs pinned packages, downloads the models, and starts the service at login on
`127.0.0.1:8120`. Package and model versions are at least seven days old (a cooling-off period for
broken or tampered releases) and pinned on this Mac.

## Use it

```bash
./imagectl create "A lighthouse at dusk, oil painting" --size landscape --open
```

```bash
./imagectl edit garden.jpg "Make it winter, keep the house the same" -o winter.jpg
```

```bash
./imagectl create 'Infographic "How tea is made": four labelled steps' --model ernie --size portrait
```

With the `upscaler` on:

```bash
./imagectl upscale old-photo.jpg --scale 2 -o large.png
```

There is no size limit but memory: 0.6 GB for each megapixel beyond 2048x2048. If a size does not fit,
the error says which would. It sharpens as it enlarges, so very small details, such as tiny print, are its best guess.

Images are saved in `~/Pictures/image-gen`; the server never deletes them. `imagectl --help` lists
the rest: `status`, `models`, `unload`, `tokens`, `config`, `selftest`, `update`, `logs`...

### Claude Code

```bash
./imagectl connect claude-code
```

New sessions then have `create_image`, `edit_image`, `upscale_image` (if set up), `get_image`, `prepare_upload` and
`list_models`. An agent gets the path of the saved image and a small preview to look at.

### Other programs

Give each program its own token (shown once, stored hashed):

```bash
./imagectl tokens add my-agent
```

Then point it at `http://127.0.0.1:8120/v1` with that token as the API key. Common OpenAI model
names (`gpt-image-1`, ...) work. MCP clients use `http://127.0.0.1:8120/mcp` with the header
`Authorization: Bearer <token>`.

```python
client = openai.OpenAI(base_url="http://127.0.0.1:8120/v1", api_key=token)
client.images.generate(model="gpt-image-1", prompt="a red fox", size="1024x1024")
```

`size` is `WIDTHxHEIGHT` (256 to 2048 per side, 2.36 megapixels in all), an aspect ratio
from `1:4` to `4:1` such as `16:9` (1280x720) or `9:16`, `auto`, or `square`, `landscape`, `portrait`,
`wide`, `tall`. `n` goes up to 4. Extra field: `seed`. Not supported:
`mask`, `stream`. Enlarging has its own route, `/v1/images/upscales`, with a form of `image` and,
optionally, `scale`. The reply also has `file` (where it was saved) and `seed`.

### Agents in a container

Such an agent sees other paths than the Mac. Give it an output folder that is also mounted in the
container, and say what the container calls it (in `config.local.toml`):

```toml
[images.consumers.my-agent]          # the name of its token
output_dir = "~/Documents/Agent/Images"
client_dir = "/data/Images"
```

It then gets `/data/Images/...` paths, can edit those images by path, and sees nobody else's. For
files the server cannot read, the agent calls `prepare_upload` and sends them with `curl`. Slow
requests answer with a job number after 45 seconds, or after the `wait_s` the agent asks for, 90 at
most. Give the client a time limit of 120 seconds or more per call.

## Memory

A model starts only if it leaves `min_free_gb` (3 GB) free. While it draws, a watchdog ends it if
free memory falls under `stop_below_gb` (1.5 GB), so it cannot push the Mac into heavy swapping. The
caller, an agent too, gets a `memory_short` error saying how much is needed, how much is free and
which models would fit. Requests are handled one at a time.

## Configuration

`config.toml` holds the defaults. Put this Mac's settings in `config.local.toml` (never committed;
`cp config.example.toml config.local.toml` gives you a starting point),
which may pull in another file with `include = "..."`. Check with `imagectl config`, apply with
`imagectl restart`.

## Update

```bash
./imagectl update --check
```

`imagectl update` moves uv, Python (patch releases of 3.15), packages and models to their newest
releases at least seven days old, runs the tests, restarts, makes a test image with each model, and restores
the previous versions if anything fails.
`imagectl autoupdate enable` does that weekly. If memory is short at that moment, the test image is
skipped and the update is kept; run `imagectl selftest` later.

After an update the version before it stays complete in `.previous/`, and everything older is deleted.
`imagectl update --back` returns to it and turns automatic updates off, because the next one would install
the same versions again; a second time returns to the newer version. `imagectl update --cleanup` only
deletes old downloads.

A new minor version of Python, and package releases beyond the limits in `pyproject.toml`, are not
installed by an update: `imagectl update --check` names those that are out.

## Orion Playbook Toolkit app

This tool follows version 1 of the
[Orion Playbook tool contract](https://github.com/orionplaybook/orion-toolkit/blob/main/docs/TOOL-CONTRACT.md),
so the Orion Playbook Toolkit app can set it up, operate it and use it. `orion-tool.json` describes it
(id `image`); the app installs it with `scripts/install.sh` and then drives `imagectl`:

- `version`, `status`, `config`, `models list`, `models discover`, `models add`, `tokens list`,
  `tokens add NAME`, `update --check` and `autoupdate status` take `--json`
  and print one JSON object (a failure is `{"error": {"code", "message"}}`, exit 1). `status`,
  `config`, `models list` and `tokens list` exit 0 when the service is stopped; `imagectl check` is
  the command whose exit code says whether it is healthy.
- `start`, `stop`, `restart`, `selftest`, `models remove`, `models unload`, `models default`, `models rename`, `models clean`, `update`,
  `autoupdate enable|disable` and `logs`.
- MCP at `/mcp`, the app's advanced mode, with the token from `tokens add orion-toolkit --json`.

`config --json` says where images are saved (`saves_to`: the folder for every client, and those of
the clients with their own), and never shows a secret: tokens are stored hashed in their own file, and for the TLS key
only whether one is set.

## Security and privacy

- Listens on this Mac only. Every request needs a token, except `/health` and one-time links.
- Off loopback it refuses to start without HTTPS unless you opt in.
- So that no web site can reach it through a browser, a request must call it `127.0.0.1`, `localhost`,
  `host.docker.internal` or any name without a dot. Others get error 421, or 403 for a web page's
  `Origin`. Behind a proxy that passes its own name on, set `allowed_hosts = ["images.example.com"]` under
  `[server]`. With another `host`, this check is off until `allowed_hosts` is set.
- A client can name only files in its own folders; links that lead elsewhere are refused. Source
  images are decoded and rewritten before the model process sees them.
- Prompts are not logged, and not written into the images unless `save_prompt = true`. The first
  words of the prompt are in the file name. Each PNG says that it is AI-generated, by which model.
- **There is no content filter.** The models draw what they are asked to. Keep that in mind when you
  hand out tokens.

## Uninstall

```bash
scripts/uninstall.sh
```

`--purge` also removes the environment, models, tokens and logs. Images are never removed.

## Develop

`.venv/bin/python -m pytest` runs the tests with a stand-in for the model process (no
downloads; they still need the graphics chip to be reachable, so not in a sandbox). `scripts/check-repo.sh`
checks what git would commit.

MIT licence. Models and libraries are downloaded at install time and have their own licences.
