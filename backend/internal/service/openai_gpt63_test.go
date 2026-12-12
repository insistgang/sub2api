//go:build unit

package service

import (
	"testing"

	"github.com/Wei-Shaw/sub2api/internal/pkg/openai"
	"github.com/stretchr/testify/require"
	"github.com/tidwall/gjson"
)

func TestGPT63AstraIdentityAndCatalog(t *testing.T) {
	const model = "gpt-6.3-astra"
	require.Contains(t, openai.DefaultModelIDs(), model)
	for _, alias := range []string{model, "openai/GPT_6.3_ASTRA", model + "-max", model + "-openai-compact"} {
		require.Equal(t, model, normalizeKnownOpenAICodexModel(alias))
		require.Equal(t, model, normalizeCodexModel(alias))
		require.Equal(t, model, NormalizeOpenAICompatRequestedModel(alias))
		require.True(t, openai.RequiresResponsesForToolCalls(alias))
		require.True(t, shouldAutoInjectPromptCacheKeyForCompat(alias))
		require.NotContains(t, openai.CodexBaseInstructionsForModel(alias), "based on GPT-5")
	}
	for _, invalid := range []string{"gpt-6.3", "gpt-6.3-sol", "gpt-6.3-astra-preview", "gpt-6.3-astra-invalid"} {
		require.Empty(t, normalizeKnownOpenAICodexModel(invalid))
	}
	manifest, err := BuildCodexModelsManifest([]string{model})
	require.NoError(t, err)
	m := gjson.GetBytes(manifest, "models.0")
	require.Equal(t, model, m.Get("slug").String())
	require.Equal(t, "low", m.Get("default_reasoning_level").String())
	require.EqualValues(t, 272000, m.Get("context_window").Int())
	require.EqualValues(t, 872000, m.Get("max_context_window").Int())
	require.EqualValues(t, 128000, m.Get("max_output_tokens").Int())
	require.Equal(t, "freeform", m.Get("apply_patch_tool_type").String())
	require.JSONEq(t, `["text","image","audio"]`, m.Get("input_modalities").Raw)
	require.JSONEq(t, `["low","medium","high","xhigh","max","ultra","persistent"]`, m.Get("supported_reasoning_levels.#.effort").Raw)
	require.JSONEq(t, `["priority"]`, m.Get("service_tiers.#.id").Raw)
	require.True(t, m.Get("supports_search_tool").Bool())
	account := newCodexModelsAPIKeyTestAccount("https://api.openai.com/v1")
	adjusted, err := adjustAPIKeyCodexModelsManifest([]byte(`{"models":[{"slug":"gpt-6.3-astra","use_responses_lite":true}]}`), account)
	require.NoError(t, err)
	require.False(t, gjson.GetBytes(adjusted, "models.0.use_responses_lite").Bool())
}

func TestGPT63AstraRequestPolicy(t *testing.T) {
	const model = "gpt-6.3-astra"
	for _, effort := range []string{"low", "medium", "high", "xhigh", "max"} {
		require.NoError(t, openai.ValidateModelReasoningEffort(model, effort))
		require.Equal(t, effort, normalizeOpenAIReasoningEffortForModel(effort, model))
	}
	for _, effort := range []string{"none", "minimal", "ultra", "persistent", "invalid"} {
		require.Error(t, openai.ValidateModelReasoningEffort(model, effort))
	}
	for _, body := range []string{`{"reasoning":{"effort":"none"}}`, `{"reasoning_effort":"minimal"}`, `{"output_config":{"effort":"ultra"}}`, `{"model":"gpt-6.3-astra-none"}`, `{"thinking":{"type":"disabled"}}`, `{"service_tier":"ultrafast"}`, `{"service_tier":"flex"}`, `{"prompt_cache_options":{"ttl":"12h"}}`, `{"reasoning":{"effort":"high","experimental":{"persistent":{"deadline":"24h"}}}}`} {
		require.Error(t, validateGPT61SolCompatRequest([]byte(body), model), body)
	}
	body := []byte(`{"model":"public","service_tier":"priority","temperature":0.4,"tools":[{"type":"clock"}],"reasoning":{"experimental":{"persistent":{"deadline":"24h"}}}}`)
	out, _, err := normalizeOpenAIResponsesReasoningMode(body, model)
	require.NoError(t, err)
	require.Equal(t, "24h", gjson.GetBytes(out, "reasoning.experimental.persistent.deadline").String())
	require.False(t, gjson.GetBytes(out, "temperature").Exists())
	require.False(t, gjson.GetBytes(out, "reasoning.effort").Exists())
	require.NoError(t, validateGPT61SolCompatRequest([]byte(`{"service_tier":"ultrafast","reasoning":{"effort":"ultra"}}`), "gpt-6.2-astra"))
}

// Codex uses a different wire format for Persistent mode than the public
// Responses API. The client controls the deadline, not a fixed effort level.
func TestGPT63CodexPersistentWireFormat(t *testing.T) {
	const model = "gpt-6.3-astra"
	for _, kind := range []string{"turn", "compaction"} {
		body := []byte(`{"model":"gpt-6.3-astra","service_tier":"priority","reasoning":{"effort":"disabled","context":"all_turns"},"client_metadata":{"x-codex-turn-metadata":"{\"request_kind\":\"` + kind + `\",\"reasoning_effort\":\"persistent\"}"}}`)
		require.NoError(t, validateGPT62PlusCompatRequest(body, model))
		out, changed, err := normalizeOpenAIResponsesReasoningMode(body, model)
		require.NoError(t, err)
		require.False(t, changed)
		require.JSONEq(t, string(body), string(out))
		require.Error(t, validateGPT62PlusCompatRequest(body, "gpt-6.2-astra"))
	}
	for _, body := range []string{
		`{"reasoning":{"effort":"disabled"}}`,
		`{"reasoning":{"effort":"disabled","context":"all_turns"}}`,
		`{"reasoning":{"effort":"disabled","context":"all_turns"},"client_metadata":{"x-codex-turn-metadata":"{\"reasoning_effort\":\"high\"}"}}`,
		`{"reasoning":{"effort":"disabled","context":"all_turns"},"client_metadata":{"x-codex-turn-metadata":"not json"}}`,
		`{"reasoning":{"effort":"disabled","context":"all_turns"},"client_metadata":{"x-codex-turn-metadata":"{\"reasoning_effort\":\"persistent\"}"},"service_tier":"ultrafast"}`,
		`{"reasoning":{"effort":"disabled","context":"all_turns"},"client_metadata":{"x-codex-turn-metadata":"{\"reasoning_effort\":\"persistent\"}"},"reasoning_effort":"high"}`,
		`{"reasoning":{"effort":"disabled","context":"all_turns"},"client_metadata":{"x-codex-turn-metadata":"{\"reasoning_effort\":\"persistent\"}"},"output_config":{"effort":"disabled"}}`,
	} {
		require.Error(t, validateGPT62PlusCompatRequest([]byte(body), model), body)
	}
}
