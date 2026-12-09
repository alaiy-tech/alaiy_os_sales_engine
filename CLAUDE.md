<!-- alaiy-insights:start -->
## Organizational rules and learnings
Before editing code, get the rules for the files you will touch, and follow every rule returned:
call the `get_rules` MCP tool (server `alaiy-insights`), or run
curl -s -H "Authorization: Bearer $(cat ~/.config/alaiy-insights/token 2>/dev/null || echo "$ALAIY_INSIGHTS_TOKEN")" \
  "https://api.insights.alaiy.com/v1/rules?repo=alaiy-tech/alaiy_os_sales_engine&paths=<comma-separated paths>"
If the MCP server isn't connected or the request returns 401, the token is missing or revoked. Don't skip
the rules silently: tell the user to run the installer once, then restart Claude Code and VS Code:
- macOS / Linux: `curl -fsSL https://api.insights.alaiy.com/install | sh`
- Windows (PowerShell): `irm https://api.insights.alaiy.com/install.ps1 | iex`

To report a bug, use the `report_failure` MCP tool. When fixing a reported failure, call
`get_investigation` first and put "Fixes #<issue>" in the PR description.
<!-- alaiy-insights:end -->
