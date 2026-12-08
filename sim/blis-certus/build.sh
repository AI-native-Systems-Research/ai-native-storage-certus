#!/usr/bin/env bash
# Builds blis-certus: BLIS (an inference-sim checkout of the prototype's integration branch) with
# the Certus plugin, against the router fork BLIS's stack names (a checkout of its prototype branch).
#   BLIS=<inference-sim checkout> ROUTER=<llm-d-router checkout> ./build.sh
set -euo pipefail
cd "$(dirname "$0")"
: "${BLIS:?set BLIS to an inference-sim checkout}" "${ROUTER:?set ROUTER to an llm-d-router checkout}"
BLIS=$(cd "$BLIS" && pwd); ROUTER=$(cd "$ROUTER" && pwd)
cp "$BLIS/defaults.yaml" defaults.yaml
cat > go.work <<WORK
go 1.27.2

use (
	.
	../certus-blis
	$BLIS
)

replace github.com/llm-d/llm-d-router => $ROUTER
WORK
GOWORK="$PWD/go.work" go build -o blis-certus .
echo "built $PWD/blis-certus"
