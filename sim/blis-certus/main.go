// Command blis-certus is BLIS's blis binary with the Certus KV-store model compiled in. The plugin
// registers itself under the offload spec it stands for (CertusShmqOffloadingSpec), so a scenario
// whose deployment names that spec and a kv_stores entry for "certus" runs against it. BLIS's own
// binary carries no plugin; this one is built from BLIS's command package and the plugin.
package main

import (
	_ "embed"

	_ "github.com/AI-native-Systems-Research/ai-native-storage-certus/sim/certus-blis"
	"github.com/inference-sim/inference-sim/cmd"
)

// defaultsYAML is BLIS's shipped defaults.yaml, copied from the BLIS checkout by build.sh, so this
// binary runs with the same defaults as BLIS's own.
//
//go:embed defaults.yaml
var defaultsYAML []byte

func main() {
	cmd.SetBundledDefaults(defaultsYAML)
	cmd.Execute()
}
