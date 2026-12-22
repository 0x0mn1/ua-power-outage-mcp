# ua-power-outage-mcp

An MCP server that answers "when is my power off?" for Kyiv, Kyiv oblast, Dnipro and Odesa.

**Unofficial.** Not affiliated with or endorsed by DTEK, CEK or Yasno.

## Install

Requires [uv](https://docs.astral.sh/uv/). For Claude Code:

```sh
claude mcp add -s user dtek -- uvx --from git+https://github.com/0x0mn1/ua-power-outage-mcp ua-power-outage-mcp
```

For other MCP clients:

```json
{
  "mcpServers": {
    "dtek": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/0x0mn1/ua-power-outage-mcp", "ua-power-outage-mcp"]
    }
  }
}
```

## Use

- "Save Хрещатик 36 in Kyiv as home"
- "Save dacha: Odesa, group 2.1"
- "When is my power off?"

| Tool | What it does |
|---|---|
| `get_saved_outages` | Schedules for all saved places, or one by name |
| `get_outages` | Schedule for a region and group |
| `find_group` | Address to outage group |
| `save_place`, `list_places`, `remove_place` | Manage saved places |

## Regions and sources

| Region | Source | Address lookup |
|---|---|---|
| `kyiv`, `dnipro`, `dnipro-cek` | Yasno API | Yes, in Ukrainian |
| `kyiv-region`, `odesa` | [outage-data-ua](https://github.com/uapowerguardkit/outage-data-ua) | No, use your group number |

## Limits

- It reports the published schedule, not whether a house actually has power.
- Emergency shutdowns are reported only for the Yasno regions.
- The Yasno API is undocumented and can change without notice.
- The group is saved with a place and does not refresh itself. Save the place again if it changes.

## Privacy

Saved places stay on your machine in `~/.config/dtek-mcp/places.json`, readable only by you.
Looking up an address sends it to Yasno.

## Develop

```sh
uv run pytest
```

## License

MIT for the code. Schedule data belongs to its sources.
