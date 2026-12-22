# ua-power-outage-mcp

<!-- mcp-name: io.github.0x0mn1/ua-power-outage-mcp -->

An MCP server that answers "when is my power off?" for Kyiv, Kyiv oblast, Dnipro and Odesa.

**Unofficial.** Not affiliated with or endorsed by DTEK, CEK or Yasno.

## Install

Requires [uv](https://docs.astral.sh/uv/). These commands add the server for all your projects:

| Client | Command |
|---|---|
| Claude Code | `claude mcp add -s user dtek -- uvx ua-power-outage-mcp` |
| Codex | `codex mcp add dtek -- uvx ua-power-outage-mcp` |
| Antigravity CLI | `agy mcp add dtek uvx ua-power-outage-mcp` |
| opencode | `opencode mcp add --global dtek -- uvx ua-power-outage-mcp` |

Restart the client afterwards. If the first start times out while `uvx` downloads the package,
run `uvx ua-power-outage-mcp </dev/null` once and restart the client again.

Most other MCP clients accept this JSON:

```json
{
  "mcpServers": {
    "dtek": {
      "command": "uvx",
      "args": ["ua-power-outage-mcp"]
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
| `kyiv`, `dnipro`, `dnipro-cek` | Yasno API | Yes, in Ukrainian |
| `kyiv-region`, `odesa` | [outage-data-ua](https://github.com/uapowerguardkit/outage-data-ua) | No, use your group number |

## Limits

- It reports the published schedule, not whether a house actually has power.
- Emergency shutdowns are reported only for the Yasno regions.
- The Yasno API is undocumented and can change without notice.
- The group is saved with a place and does not refresh itself. Save the place again if it changes.

## Privacy

Saved places stay on your machine in `~/.config/dtek-mcp/places.json`, readable only by you.
All MCP clients on the machine share this file, and whichever client you use sends the places it reads to its AI provider.
Looking up an address sends it to Yasno.

## Develop

```sh
uv run pytest
```

## License

MIT for the code. Schedule data belongs to its sources.
