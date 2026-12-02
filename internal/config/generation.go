package config

import (
	"regexp"
	"strings"
)

// Hosted generation providers the miner supports. Each has a fixed endpoint in the generation
// sidecar; operators list them by name in order (GENERATION_PROVIDERS), never by URL.
const (
	ProviderChutes = "chutes"
	ProviderEngy   = "engy"

	DefaultChutesModel = "Qwen/Qwen3.8-27B-TEE"
	DefaultEngyModel   = "qwen3.8-27b"
)

var engyModelPattern = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,128}$`)

// GenerationProvider is the primary provider from GENERATION_PROVIDERS, an ordered
// comma-separated list such as "engy,chutes": the first supported entry (case-insensitive,
// trimmed). Entries that are not supported providers are skipped, as the sidecar does. An empty
// list means chutes. ok is false when the list names no supported provider; the sidecar then
// refuses generation.
func GenerationProvider(list string) (provider string, ok bool) {
	named := false
	for _, part := range strings.Split(list, ",") {
		p := strings.ToLower(strings.TrimSpace(part))
		if p == "" {
			continue
		}
		named = true
		if p == ProviderChutes || p == ProviderEngy {
			return p, true
		}
	}
	if !named {
		return ProviderChutes, true
	}
	return "", false
}

// AdvertisedGenerationModel is the model id the miner advertises for generation, from the
// primary provider in `provider` (GENERATION_PROVIDERS): CHUTES_MODEL for Chutes, and
// engy/<ENGY_MODEL> for Engy (an honest name, never the Chutes model id). It
// must match what the generation sidecar reports, so both read the same settings.
func AdvertisedGenerationModel(provider, chutesModel, engyModel string) string {
	if p, ok := GenerationProvider(provider); ok && p == ProviderEngy {
		m := strings.TrimSpace(engyModel)
		if m == "" {
			m = DefaultEngyModel
		}
		if !engyModelPattern.MatchString(m) {
			return ""
		}
		return "engy/" + m
	}
	if chutesModel == "" {
		return DefaultChutesModel
	}
	return chutesModel
}
