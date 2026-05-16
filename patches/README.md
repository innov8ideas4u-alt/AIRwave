# Patches

## `aetherlink-find-binary-windows.patch`

**Target:** [AetherLink-SDR-MCP](https://github.com/N-Erickson/AetherLink-SDR-MCP) `sdr_mcp/utils/validators.py`

**Why:** On Windows, Claude Code's `${PATH}` env-var substitution in `.mcp.json` didn't propagate to the MCP child process, so AetherLink's `find_binary()` couldn't locate `dump1090.exe` / `rtl_433.exe` / `satdump.exe` even though they were on the user's PATH. AetherLink also gates discovery on `os.access(p, os.X_OK)` which on Windows doesn't mean what it does on POSIX — files always pass, but the check is brittle and was already redundant on Linux where `find_binary` was using `shutil.which`.

**What the patch does:**
1. Adds Windows-specific tool-install paths (`D:\Tools\dump1090*\`, `D:\Tools\rtl_433\`, `D:\Tools\rtl-sdr\x64\`) to the common-paths search list. **Edit these paths to match your machine.**
2. Drops the `os.access(p, os.X_OK)` filter (no-op on Windows, harmless on POSIX).

**Apply:**
```powershell
cd path\to\AetherLink-SDR-MCP
git apply path\to\this\repo\patches\aetherlink-find-binary-windows.patch
```

After applying, restart Claude Code so the MCP server loads the patched module.

**Alternative — fork upstream:** the cleanest long-term fix would be to PR a `AETHERLINK_TOOL_PATHS` env-var that overrides the search list, instead of hardcoding. Easy ~10-line change to `find_binary`.
