<script setup lang="ts">
/**
 * A DCAT source's own rules of what to keep (TASKS 12.4, 12.7), for
 * administrators. Without rules of its own, a source keeps what the network
 * profile's `sources.keep` rules keep; the rules apply only when the index
 * filters DCAT sources (setting `sources.selection`), from the next harvest.
 */
import { computed, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useQuery, useQueryClient } from "@tanstack/vue-query";
import { api, type KeepRule } from "@/api";
import { ApiError } from "@/api/client";
import { keys } from "@/composables/queries";
import { toast } from "@/composables/feedback";

const props = defineProps<{ uuid: string; rules: KeepRule[] | null | undefined }>();
const { t } = useI18n();
const client = useQueryClient();

const KINDS = ["theme", "keyword", "text", "publisher", "catalog", "property"] as const;
type RuleKind = (typeof KINDS)[number];
interface Row {
  kind: RuleKind;
  property: string;
  values: string;
}

const settings = useQuery({ queryKey: keys.settings, queryFn: api.settings });
const filtering = computed(() => settings.data.value?.sources?.selection === "filter");

function toRows(rules: KeepRule[] | null | undefined): Row[] {
  return (rules ?? []).map((rule) => {
    const kind = KINDS.find((k) => rule[k] != null) ?? "keyword";
    const values = kind === "property" ? (rule.values ?? []) : ((rule[kind] as string[]) ?? []);
    return { kind, property: rule.property ?? "", values: values.join("\n") };
  });
}

const rows = ref<Row[]>(toRows(props.rules));
watch(
  () => props.rules,
  (rules) => (rows.value = toRows(rules)),
);
const own = computed(() => !!props.rules?.length);
const saving = ref(false);
const error = ref("");

function toRule(row: Row): KeepRule {
  const values = row.values
    .split("\n")
    .map((v) => v.trim())
    .filter(Boolean);
  return row.kind === "property"
    ? { property: row.property.trim(), values }
    : { [row.kind]: values };
}

async function save(rules: KeepRule[] | null) {
  saving.value = true;
  error.value = "";
  try {
    await api.setOptions(props.uuid, { sourceKeep: rules });
    await client.invalidateQueries({ queryKey: keys.entry(props.uuid) });
    toast(t("sources.rules.saved"));
  } catch (err) {
    error.value = err instanceof ApiError ? err.message : String(err);
  } finally {
    saving.value = false;
  }
}

function add() {
  rows.value.push({ kind: "keyword", property: "", values: "" });
}
function remove(index: number) {
  rows.value.splice(index, 1);
}
const complete = computed(() =>
  rows.value.every((r) => r.values.trim() && (r.kind !== "property" || r.property.trim())),
);
</script>

<template>
  <section class="card stack" aria-labelledby="rules-h">
    <h2 id="rules-h">{{ t("sources.rules.title") }}</h2>
    <p class="muted small">{{ t("sources.rules.lead") }}</p>
    <p v-if="settings.data.value && !filtering" class="notice">
      {{ t("sources.rules.notFiltering") }}
    </p>
    <p class="small">
      {{ own ? t("sources.rules.own") : t("sources.rules.profile") }}
    </p>
    <div v-for="(row, index) in rows" :key="index" class="rule">
      <label class="field">
        <span class="small">{{ t("sources.rules.kind") }}</span>
        <select v-model="row.kind" class="input select">
          <option v-for="kind in KINDS" :key="kind" :value="kind">
            {{ t(`sources.rules.kinds.${kind}`) }}
          </option>
        </select>
      </label>
      <label v-if="row.kind === 'property'" class="field">
        <span class="small">{{ t("sources.rules.property") }}</span>
        <input v-model="row.property" class="input mono" type="text" placeholder="dct:subject" />
      </label>
      <label class="field grow">
        <span class="small">{{ t("sources.rules.values") }}</span>
        <textarea
          v-model="row.values"
          class="input"
          rows="2"
          :placeholder="t(`sources.rules.hints.${row.kind}`)"
        />
      </label>
      <button type="button" class="btn ghost sm" @click="remove(index)">
        {{ t("sources.rules.remove") }}
      </button>
    </div>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <div class="row">
      <button type="button" class="btn sm" @click="add">{{ t("sources.rules.add") }}</button>
      <button
        type="button"
        class="btn primary sm"
        :disabled="saving || !rows.length || !complete"
        @click="save(rows.map(toRule))"
      >
        {{ t("sources.rules.save") }}
      </button>
      <button v-if="own" type="button" class="btn ghost sm" :disabled="saving" @click="save(null)">
        {{ t("sources.rules.useProfile") }}
      </button>
    </div>
  </section>
</template>

<style scoped>
.rule {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: var(--fair-space-2);
  padding-bottom: var(--fair-space-2);
  border-bottom: 1px solid var(--fair-separator);
}
.field {
  display: grid;
  gap: 2px;
  min-width: 0;
}
.grow {
  flex: 1 1 240px;
}
.row {
  flex-wrap: wrap;
  gap: var(--fair-space-2);
}
</style>
