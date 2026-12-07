#!/bin/sh
# Run the tracker from cron on any machine and publish the pages to a web folder.
#
#   15 10 * * *  $HOME/cdash-tracker/tools/run-cron.sh >> $HOME/cdash-tracker.log 2>&1
#
# Settings are read from ~/.cdash-tracker.env when it exists (keep it private: chmod 600), e.g.
#   GITHUB_TOKEN=...                       # read access to the source repository (5000 API calls/hour)
#   LLM_ENDPOINT=https://gateway.example.gov/v1   # any OpenAI-compatible server, or leave unset for Anthropic
#   LLM_MODEL=...                          # model name on that server
#   LLM_KEY=...                            # its key (omit for a local server that needs none)
#   SITE=$HOME/public_html/cdash-tracker   # where the pages go
#   CDASH="https://my.cdash.org/index.php?project=E3SM"
#   REPO=https://github.com/E3SM-Project/E3SM
set -eu
[ -f "$HOME/.cdash-tracker.env" ] && { set -a; . "$HOME/.cdash-tracker.env"; set +a; }
: "${SITE:=$HOME/public_html/cdash-tracker}"
: "${CDASH:=https://my.cdash.org/index.php?project=E3SM}"
: "${REPO:=https://github.com/E3SM-Project/E3SM}"
mkdir -p "$SITE/reports"
exec cdash-tracker "$CDASH" "$REPO" --date today --ref -1 --out "$SITE/reports" --site-dir "$SITE" "$@"
