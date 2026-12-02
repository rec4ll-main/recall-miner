package main

import (
	"reflect"
	"testing"
)

// The generation proxy advertises the same model id as the miner and the sidecar.
func TestAdvertisedModelsFollowGenerationProvider(t *testing.T) {
	t.Setenv("CAPABILITIES", "generate")
	t.Setenv("MODELS", "Qwen/Qwen3.8-27B-TEE")
	t.Setenv("ENGY_MODEL", "")
	t.Setenv("GENERATION_PROVIDERS", "")
	if got := configFromEnv().Models; !reflect.DeepEqual(got, []string{"Qwen/Qwen3.8-27B-TEE"}) {
		t.Fatalf("unset provider keeps MODELS: %v", got)
	}
	t.Setenv("GENERATION_PROVIDERS", "chutes,engy")
	if got := configFromEnv().Models; !reflect.DeepEqual(got, []string{"Qwen/Qwen3.8-27B-TEE"}) {
		t.Fatalf("chutes first keeps MODELS: %v", got)
	}
	t.Setenv("GENERATION_PROVIDERS", "engy,chutes")
	if got := configFromEnv().Models; !reflect.DeepEqual(got, []string{"engy/qwen3.8-27b"}) {
		t.Fatalf("engy default: %v", got)
	}
	t.Setenv("ENGY_MODEL", "other-model")
	if got := configFromEnv().Models; !reflect.DeepEqual(got, []string{"engy/other-model"}) {
		t.Fatalf("engy model: %v", got)
	}
	// Embedding/rerank proxies never change, whatever the provider.
	t.Setenv("CAPABILITIES", "embedding,rerank")
	t.Setenv("MODELS", "a/b,c/d")
	if got := configFromEnv().Models; !reflect.DeepEqual(got, []string{"a/b", "c/d"}) {
		t.Fatalf("non-generation proxy: %v", got)
	}
}
