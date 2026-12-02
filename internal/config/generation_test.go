package config

import "testing"

func TestGenerationProvider(t *testing.T) {
	for in, want := range map[string]string{
		"": "chutes", " , ": "chutes", "chutes": "chutes", " Engy ": "engy", "ENGY": "engy",
		"chutes,engy": "chutes", "engy,chutes": "engy", "openai, Engy ,chutes": "engy", "engy,engy": "engy",
	} {
		if got, ok := GenerationProvider(in); !ok || got != want {
			t.Fatalf("%q: got %q %v, want %q", in, got, ok, want)
		}
	}
	for _, in := range []string{"openai", "openai,local", "local"} {
		if _, ok := GenerationProvider(in); ok {
			t.Fatalf("%q must not be a supported provider", in)
		}
	}
}

func TestAdvertisedGenerationModel(t *testing.T) {
	cases := []struct{ provider, chutes, engy, want string }{
		{"", "Qwen/Qwen3.8-27B-TEE", "", "Qwen/Qwen3.8-27B-TEE"},
		{"chutes", "org/model", "qwen3.8-27b", "org/model"},
		{"chutes", "", "", DefaultChutesModel},
		{"engy", "Qwen/Qwen3.8-27B-TEE", "", "engy/qwen3.8-27b"},
		{"engy", "", "other-model.v2", "engy/other-model.v2"},
		{"engy", "", "org/nested", ""},
		{"unknown", "org/model", "", "org/model"},
	}
	for _, c := range cases {
		if got := AdvertisedGenerationModel(c.provider, c.chutes, c.engy); got != c.want {
			t.Fatalf("%+v: got %q", c, got)
		}
	}
}

func TestFromEnvAdvertisesEngyModel(t *testing.T) {
	t.Setenv("CHUTES_MODEL", "Qwen/Qwen3.8-27B-TEE")
	t.Setenv("GENERATION_PROVIDERS", "engy,chutes")
	t.Setenv("ENGY_MODEL", "")
	if got := FromEnv().GenerationModel; got != "engy/qwen3.8-27b" {
		t.Fatalf("engy: got %q", got)
	}
	t.Setenv("GENERATION_PROVIDERS", "chutes,engy")
	if got := FromEnv().GenerationModel; got != "Qwen/Qwen3.8-27B-TEE" {
		t.Fatalf("chutes first: got %q", got)
	}
	t.Setenv("GENERATION_PROVIDERS", "")
	if got := FromEnv().GenerationModel; got != "Qwen/Qwen3.8-27B-TEE" {
		t.Fatalf("default chutes: got %q", got)
	}
}
