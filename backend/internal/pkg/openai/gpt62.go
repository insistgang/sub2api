package openai

import (
	"fmt"
	"strings"
)

// GPT62PlusModelIdentity recognizes the published IDs and local effort/compact
// aliases. Unknown suffixes must not claim another model's capabilities.
func GPT62PlusModelIdentity(model string) (base, effort string) {
	canonical := CanonicalizeOpenAIModelAliasSpelling(model)
	for _, candidate := range []string{"gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol"} {
		if canonical == candidate {
			return candidate, ""
		}
		suffix, ok := strings.CutPrefix(canonical, candidate+"-")
		if !ok {
			continue
		}
		switch suffix {
		case "persistent":
			if candidate == "gpt-6.3-astra" {
				return candidate, suffix
			}
		case "openai-compact":
			return candidate, ""
		case "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra":
			return candidate, suffix
		}
	}
	return "", ""
}

func IsGPT62PlusModelSpelling(model string) bool {
	base, _ := GPT62PlusModelIdentity(model)
	return base != ""
}

// IsGPT62ModelSpelling limits 6.2-specific Ultra and Ultrafast policies.
func IsGPT62ModelSpelling(model string) bool {
	base, _ := GPT62PlusModelIdentity(model)
	return base == "gpt-6.2-astra" || base == "gpt-6.2-sol"
}

func ValidateGPT62PlusReasoningEffort(model, effort string) error {
	base, aliasEffort := GPT62PlusModelIdentity(model)
	if base == "" {
		return nil
	}
	// Ultra and Persistent are Codex workflows. GPT-6.3 accepts only
	// fixed inference efforts on the wire, or an omitted effort.
	if base == "gpt-6.3-astra" {
		for _, value := range []string{aliasEffort, strings.ToLower(strings.TrimSpace(effort))} {
			switch value {
			case "", "low", "medium", "high", "xhigh", "max":
			default:
				return fmt.Errorf("%s does not support reasoning effort %q; use low, medium, high, xhigh or max", base, value)
			}
		}
		return nil
	}
	if aliasEffort == "none" || aliasEffort == "minimal" {
		return fmt.Errorf("%s does not support reasoning effort %q; use low, medium, high, xhigh, max or ultra", base, aliasEffort)
	}
	switch strings.ToLower(strings.TrimSpace(effort)) {
	case "", "low", "medium", "high", "xhigh", "max", "ultra":
		return nil
	}
	return fmt.Errorf("%s does not support reasoning effort %q; use low, medium, high, xhigh, max or ultra", base, effort)
}
