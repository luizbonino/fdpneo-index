<script setup lang="ts">
/**
 * The indexes below this one that list an FDP or source (TASKS 16.6), and,
 * for one copied through a child index, which child (TASKS 16.4).
 */
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import { useQuery } from "@tanstack/vue-query";
import { api, type EntryDetail } from "@/api";
import { keys } from "@/composables/queries";
import { hostOf } from "@/utils/format";

const props = defineProps<{ entry: EntryDetail }>();
const { t } = useI18n();

const memberships = useQuery({
  queryKey: computed(() => keys.memberships(props.entry.uuid)),
  queryFn: () => api.memberships(props.entry.uuid),
});
const rows = computed(() => memberships.data.value ?? []);
const through = computed(() =>
  props.entry.through ? rows.value.find((m) => m.child === props.entry.through) : undefined,
);
</script>

<template>
  <section v-if="rows.length || entry.through" class="card stack" aria-labelledby="listed-h">
    <h2 id="listed-h">{{ t("hierarchy.listedBy") }}</h2>
    <p class="muted small">
      {{
        entry.through
          ? t("hierarchy.copiedThrough", { index: through?.title || hostOf(through?.index ?? "") })
          : entry.direct
            ? t("hierarchy.alsoListed")
            : t("hierarchy.readHere")
      }}
    </p>
    <ul class="listed">
      <li v-for="row in rows" :key="row.index">
        <router-link v-if="row.depth === 1" :to="{ name: 'entry', params: { uuid: row.child } }">
          {{ row.title || hostOf(row.index) }}
        </router-link>
        <span v-else>{{ row.title || hostOf(row.index) }}</span>
        <span class="muted small">{{
          row.depth === 1 ? t("hierarchy.child") : t("hierarchy.deeper", { n: row.depth })
        }}</span>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.listed {
  margin: 0;
  padding: 0;
  list-style: none;
  display: grid;
  gap: var(--fair-space-1);
}
.listed li {
  display: flex;
  flex-wrap: wrap;
  gap: var(--fair-space-2);
  align-items: baseline;
}
</style>
