<script setup lang="ts">
/**
 * A child index (TASKS 16.4, 16.6, 16.7): what the index last read of it, the
 * indexes below it, links to its FDPs and records, and, for administrators,
 * the choice to read its FDPs here instead of copying them through it.
 */
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useQueryClient } from "@tanstack/vue-query";
import { api, type EntryDetail } from "@/api";
import { session } from "@/auth/session";
import { keys, useServiceInfo } from "@/composables/queries";
import { toast } from "@/composables/feedback";
import { absoluteTime, hostOf, relativeTime } from "@/utils/format";
import HelpTip from "@/components/HelpTip.vue";

const props = defineProps<{ entry: EntryDetail }>();
const { t } = useI18n();
const client = useQueryClient();
const info = useServiceInfo();

const child = computed(() => props.entry.childIndex ?? null);
const iri = computed(() => child.value?.iri ?? props.entry.currentMetadata?.repositoryUri ?? "");
const below = computed(() => {
  const nodes = child.value?.indexes ?? [];
  const depth = (parent: string | null | undefined): number => {
    let level = 0;
    while (parent && level < 6) {
      level += 1;
      parent = nodes.find((n) => n.iri === parent)?.parent;
    }
    return level;
  };
  return nodes.map((node) => ({ ...node, depth: depth(node.parent) }));
});

const busy = ref(false);
async function setDirectly(harvestDirectly: boolean) {
  busy.value = true;
  try {
    await api.setOptions(props.entry.uuid, { harvestDirectly });
    await client.invalidateQueries({ queryKey: keys.entry(props.entry.uuid) });
    await client.invalidateQueries({ queryKey: ["entries"] });
    toast(t(harvestDirectly ? "hierarchy.directlyOn" : "hierarchy.directlyOff"));
  } catch (err) {
    toast((err as Error).message, "error");
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="card stack" aria-labelledby="child-index-h">
    <h2 id="child-index-h">{{ t("hierarchy.title") }}</h2>
    <p class="muted small">{{ t("hierarchy.lead") }}</p>
    <p v-if="!child" class="muted">{{ t("hierarchy.notRead") }}</p>
    <template v-else>
      <dl class="facts">
        <dt>{{ t("hierarchy.iri") }}</dt>
        <dd class="mono small">{{ child.iri }}</dd>
        <dt>{{ t("hierarchy.members") }}</dt>
        <dd>{{ t("hierarchy.membersCount", { n: child.members }, child.members) }}</dd>
        <template v-if="child.dropped">
          <dt>{{ t("hierarchy.dropped") }}</dt>
          <dd>
            {{ child.dropped }}
            <HelpTip :title="t('hierarchy.dropped')" :text="t('hierarchy.droppedHelp')" />
          </dd>
        </template>
        <dt>{{ t("hierarchy.feed") }}</dt>
        <dd>
          <a v-if="child.feed" class="mono small" :href="child.feed" target="_blank" rel="noopener"
            >{{ child.feed }} ↗</a
          >
          <span v-else class="muted">{{ t("hierarchy.noFeed") }}</span>
        </dd>
        <template v-if="!child.harvestDirectly">
          <dt>{{ t("hierarchy.lastFullRead") }}</dt>
          <dd :title="absoluteTime(child.lastFullRead)">
            {{ child.lastFullRead ? relativeTime(child.lastFullRead) : t("hierarchy.never") }}
          </dd>
        </template>
      </dl>
      <div v-if="below.length" class="stack below">
        <h3>{{ t("hierarchy.below") }}</h3>
        <ul class="tree">
          <li
            v-for="node in below"
            :key="node.iri"
            :style="{ paddingInlineStart: `calc(${node.depth} * var(--fair-space-4))` }"
          >
            {{ node.title || hostOf(node.iri) }}
            <span class="mono small muted">{{ node.iri }}</span>
          </li>
        </ul>
      </div>
      <div class="row">
        <router-link class="btn" :to="{ name: 'directory', query: { via: iri } }">
          {{ t("hierarchy.itsFdps") }}
        </router-link>
        <router-link
          v-if="info.data.value?.search && entry.permit === 'ACCEPTED'"
          class="btn primary"
          :to="{ name: 'search', query: { via: iri } }"
        >
          {{ t("hierarchy.search") }}
        </router-link>
      </div>
      <label v-if="session.isAdmin" class="check">
        <input
          type="checkbox"
          :checked="child.harvestDirectly"
          :disabled="busy"
          @change="setDirectly(($event.target as HTMLInputElement).checked)"
        />
        {{ t("hierarchy.directly") }}
        <HelpTip :title="t('hierarchy.directly')" :text="t('hierarchy.directlyHelp')" />
      </label>
    </template>
  </section>
</template>

<style scoped>
.tree {
  margin: 0;
  padding: 0;
  list-style: none;
  display: grid;
  gap: var(--fair-space-1);
}
.tree li {
  display: flex;
  flex-wrap: wrap;
  gap: var(--fair-space-2);
  align-items: baseline;
  min-width: 0;
  overflow-wrap: anywhere;
}
.below h3 {
  margin: 0;
  font-size: var(--fair-text-sm);
}
.check {
  display: flex;
  align-items: center;
  gap: var(--fair-space-2);
}
dd a {
  overflow-wrap: anywhere;
}
</style>
