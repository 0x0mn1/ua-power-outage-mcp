# ua-power-outage-mcp

<!-- mcp-name: io.github.0x0mn1/ua-power-outage-mcp -->

An MCP server that answers "when is my power off?" for Kyiv, Kyiv oblast, Dnipro and Odesa.

**Unofficial.** Not affiliated with or endorsed by DTEK, CEK or Yasno.

## Install

Requires [uv](https://docs.astral.sh/uv/). These commands add the server for all your projects:

| Client | Command |
|---|---|
| Claude Code | `claude mcp add -s user dtek -- uvx ua-power-outage-mcp@latest` |
| Codex | `codex mcp add dtek -- uvx ua-power-outage-mcp@latest` |
| Antigravity CLI | `agy mcp add dtek uvx ua-power-outage-mcp@latest` |
| opencode | `opencode mcp add --global dtek -- uvx ua-power-outage-mcp@latest` |

With `@latest`, the server updates itself whenever the client starts it.

Restart the client afterwards. If the first start times out while `uvx` downloads the package,
run `uvx ua-power-outage-mcp@latest </dev/null` once and restart the client again.

Most other MCP clients accept this JSON:

```json
{
  "mcpServers": {
    "dtek": {
      "command": "uvx",
      "args": ["ua-power-outage-mcp@latest"]
    }
  }
}
```

### Optional: skip the tool lookup

Some clients look up a tool's definition before calling it. Claude Code needs no setup:
`get_saved_outages` is already marked to load upfront. For the others, add this to the `dtek` entry:

| Client | Where | Setting |
|---|---|---|
| Antigravity | `mcpServers.dtek` in `~/.gemini/config/mcp_config.json` | `"tools": {"get_saved_outages": {"eager": true}}` |
| opencode | `mcp.servers.dtek` in your opencode config | `"codemode": false` (exposes all the tools directly) |

## Use

- "Save Хрещатик 36 in Kyiv as home"
- "Save dacha: Odesa, group 2.1"
- "Save вул. Дерибасівська 1, Одеса as work"
- "Save Хрещатик 22 in Kyiv as family/mom"
- "When is my power off?"
- "Does my family have power?" covers every place saved as `family/...`

| Tool | What it does |
|---|---|
| `get_saved_outages` | Schedules for all saved places, or one place or group by name |
| `get_outages` | Schedule for a region and group |
| `find_group` | Address to outage group |
| `save_place`, `list_places`, `remove_place` | Manage saved places |

## Regions and sources

| Region | Source | Address lookup |
|---|---|---|
| `kyiv`, `dnipro` | DTEK website, general status from the Yasno API | Yes, in Ukrainian |
| `dnipro-cek` | Yasno API, no repairs | Yes, in Ukrainian |
| `kyiv-region`, `odesa` | DTEK website | Yes, in Ukrainian |

A place saved by address also reports repairs and emergency outages at that house, with DTEK's
estimated end time. Places saved by group, or by version 0.1.3 and older, get the schedule only:
save them again by address to add repairs.

During emergency shutdowns Yasno drops the schedule, but outages may still follow DTEK's. In `kyiv`
and `dnipro` you get both: DTEK's times, and Yasno's status with a warning. If DTEK has no schedule
for a day or is down, Yasno's is used.

If several power lines feed a house, save it with the other lines' groups in `extra_groups`. Each
line is then reported separately.

## Limits

- It reports the published schedule, not whether a house actually has power.
- In `kyiv-region` and `odesa`, emergency shutdowns are reported only for places saved by address.
- The Yasno and DTEK APIs are undocumented and can change without notice.
- The group is saved with a place and does not refresh itself. Save the place again if it changes.

## Privacy

Saved places stay on your machine in `~/.config/dtek-mcp/places.json`, readable only by you.
All MCP clients on the machine share this file, and whichever client you use sends the places it reads to its AI provider.
Looking up an address sends it to Yasno, except in `kyiv-region` and `odesa`.
Everywhere but `dnipro-cek`, the city and street also go to DTEK, on lookup and on every check of
a place saved by address. The house number is never sent to DTEK.

## Develop

```sh
uv run pytest
```

## License

MIT for the code. Schedule data belongs to its sources.
