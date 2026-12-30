<script setup>
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTopicApi } from '../composables/useTopicApi'
import { useReaderPrefs } from '../composables/useReaderPrefs'
import StoryCard from '../components/StoryCard.vue'

const route = useRoute()
const router = useRouter()
const { topicSlug, apiUrl, authHeaders } = useTopicApi()
const {
  readingDepth,
  fontSize,
  mutedKeywords,
  hideRead,
  preferredLanguage,
  isRead,
  markRead,
  toggleRead,
  markAllRead,
  addMutedKeyword,
  removeMutedKeyword,
  isStoryMuted,
} = useReaderPrefs()

const edition = ref(null)
const editionsList = ref([])
const lenses = ref([])
const activeLensId = ref(null)
const languages = ref([])
const fallbackStories = ref([])
const isFallbackMode = ref(false)
const loading = ref(true)
const error = ref(null)
const generating = ref(false)
const generateError = ref(null)
const showMutedPanel = ref(false)
const showHiddenMuted = ref(false)
const newMuteWord = ref('')
const isOffline = ref(typeof navigator !== 'undefined' ? !navigator.onLine : false)

const isLoggedIn = computed(() => Boolean(localStorage.getItem('embird_token')))

const FONT_SIZES = ['sm', 'md', 'lg', 'xl']

const stepFontSize = (delta) => {
  const idx = FONT_SIZES.indexOf(fontSize.value)
  const next = Math.min(FONT_SIZES.length - 1, Math.max(0, (idx === -1 ? 1 : idx) + delta))
  fontSize.value = FONT_SIZES[next]
}

const sourceDomain = (url) => {
  try {
    return new URL(url).hostname.replace(/^www\./, '')
  } catch {
    return url || ''
  }
}

// Convert legacy /news/clusters payload into StoryCard-compatible items when no edition exists yet
function mapClustersToFallbackStories(clusterData) {
  const groups = []
  for (const [clusterId, cluster] of Object.entries(clusterData || {})) {
    const parentKeywords = cluster.name || `Cluster ${clusterId}`
    if (cluster.subclusters && cluster.subclusters.length > 1) {
      for (const sub of cluster.subclusters) {
        groups.push({ key: `${clusterId}-${sub.name}`, name: sub.name, articles: sub.articles || [] })
      }
    } else {
      groups.push({ key: String(clusterId), name: parentKeywords, articles: cluster.articles || [] })
    }
  }

  const scored = groups
    .filter((g) => g.articles.length > 0)
    .map((g) => {
      const domains = new Set(g.articles.map((a) => sourceDomain(a.url || a.source_url)).filter(Boolean))
      const sorted = [...g.articles].sort((a, b) => (b.similarity || 0) - (a.similarity || 0))
      const lead = sorted[0]
      const categoryTag = (g.name || '').split(',')[0]?.trim() || null
      return {
        id: `cluster-${g.key}`,
        cluster_key: `live:${topicSlug.value}:${g.key}`,
        headline: lead.title,
        short_summary: (lead.summary || '').slice(0, 320),
        category_tag: categoryTag,
        talking_points: sorted.slice(1, 5).map((a) => `${a.title} (${sourceDomain(a.url || a.source_url)})`),
        perspectives: [],
        background: null,
        quote: null,
        timeline: [],
        image_url: sorted.find((a) => a.image_url)?.image_url || null,
        citations: sorted.map((a) => ({
          news_id: a.id,
          title: a.title,
          url: a.url,
          source_url: a.source_url,
          publisher: sourceDomain(a.source_url || a.url),
          domain: sourceDomain(a.url || a.source_url),
          published_at: a.published_at || a.first_seen_at,
        })),
        source_count: Math.max(domains.size, 1),
        article_count: g.articles.length,
        is_developing: false,
        synthesized: false,
        _score: domains.size * 25 + g.articles.length * 8,
      }
    })
    .sort((a, b) => b._score - a._score)

  return scored.map((item, i) => ({ ...item, rank: i + 1 }))
}

const fetchLenses = async () => {
  try {
    const res = await fetch(apiUrl('/preference-vectors'))
    lenses.value = res.ok ? await res.json() : []
  } catch {
    lenses.value = []
  }
}

const fetchLanguages = async () => {
  try {
    const res = await fetch('/api/languages')
    if (res.ok) languages.value = await res.json()
  } catch {
    // Ignore
  }
}

const fetchBriefing = async () => {
  loading.value = true
  error.value = null
  generateError.value = null
  isFallbackMode.value = false
  showHiddenMuted.value = false

  try {
    // 1. Fetch available editions list (for Time Travel)
    const listRes = await fetch(apiUrl('/editions?limit=30'))
    editionsList.value = listRes.ok ? await listRes.json() : []

    // 2. Fetch requested date/slot or latest published edition (with optional Lens + Language)
    const targetDate = route.query.date
    const targetSlot = route.query.slot
    const params = new URLSearchParams()
    if (targetSlot && targetDate) params.set('slot', targetSlot)
    if (activeLensId.value) params.set('lens_id', String(activeLensId.value))
    if (preferredLanguage.value) params.set('lang', preferredLanguage.value)
    const qs = params.toString() ? `?${params.toString()}` : ''

    const editionEndpoint = targetDate
      ? apiUrl(`/editions/${encodeURIComponent(targetDate)}${qs}`)
      : apiUrl(`/editions/latest${qs}`)

    const edRes = await fetch(editionEndpoint)
    if (edRes.ok) {
      edition.value = await edRes.json()
      fallbackStories.value = []
      return
    }

    if (edRes.status === 404 && !targetDate) {
      // Graceful fallback to live clustered stories until first edition is generated
      edition.value = null
      isFallbackMode.value = true
      const clusterRes = await fetch(apiUrl('/news/clusters'))
      if (!clusterRes.ok) throw new Error('Failed to load stories')
      const clusterData = await clusterRes.json()
      fallbackStories.value = mapClustersToFallbackStories(clusterData)
      return
    }

    const errBody = await edRes.json().catch(() => ({}))
    throw new Error(errBody.detail || 'Edition not found')
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

const generateEditionNow = async () => {
  try {
    generating.value = true
    generateError.value = null
    const response = await fetch(apiUrl('/editions/generate'), {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ slot: 'daily', force: true }),
    })
    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      throw new Error(data.detail || 'Failed to generate edition')
    }
    if (route.query.date) {
      await router.replace({ query: {} })
    }
    await fetchBriefing()
  } catch (err) {
    generateError.value = err.message
  } finally {
    generating.value = false
  }
}

const allStories = computed(() => {
  if (edition.value && Array.isArray(edition.value.stories)) {
    return edition.value.stories
  }
  return fallbackStories.value
})

const mutedCount = computed(() => allStories.value.filter((s) => isStoryMuted(s)).length)

const visibleStories = computed(() => {
  return allStories.value.filter((story) => {
    if (!showHiddenMuted.value && isStoryMuted(story)) return false
    if (hideRead.value && isRead(story)) return false
    return true
  })
})

const unmutedStories = computed(() =>
  showHiddenMuted.value ? allStories.value : allStories.value.filter((s) => !isStoryMuted(s))
)

const readCount = computed(() => unmutedStories.value.filter((s) => isRead(s)).length)

const progressPercent = computed(() => {
  if (!unmutedStories.value.length) return 0
  return Math.round((readCount.value / unmutedStories.value.length) * 100)
})

const isAllCaughtUp = computed(
  () => unmutedStories.value.length > 0 && readCount.value >= unmutedStories.value.length
)

const currentEditionIndex = computed(() => {
  if (!edition.value || !editionsList.value.length) return -1
  return editionsList.value.findIndex((e) => e.id === edition.value.id)
})

const hasOlderEdition = computed(
  () => currentEditionIndex.value >= 0 && currentEditionIndex.value < editionsList.value.length - 1
)
const hasNewerEdition = computed(() => currentEditionIndex.value > 0)

const selectEdition = (ed) => {
  if (!ed) return
  if (editionsList.value[0] && ed.id === editionsList.value[0].id) {
    router.push({ path: `/${topicSlug.value}/` })
  } else {
    router.push({
      path: `/${topicSlug.value}/`,
      query: { date: ed.edition_date, slot: ed.slot },
    })
  }
}

const selectDateFromTimeline = (dateStr) => {
  if (!dateStr) return
  router.push({ path: `/${topicSlug.value}/`, query: { date: dateStr } })
}

const onEditionSelectChange = (event) => {
  const id = Number(event.target.value)
  const target = editionsList.value.find((e) => e.id === id)
  if (target) selectEdition(target)
}

const handleAddMute = () => {
  if (addMutedKeyword(newMuteWord.value)) {
    newMuteWord.value = ''
  }
}

const formatEditionDate = (dateStr) => {
  if (!dateStr) return ''
  const [y, m, d] = dateStr.split('-').map(Number)
  const dt = new Date(Date.UTC(y, m - 1, d))
  return dt.toLocaleDateString(undefined, {
    weekday: 'short',
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    timeZone: 'UTC',
  })
}

const formatEditionOption = (ed) => {
  const datePart = formatEditionDate(ed.edition_date)
  return `${datePart} · ${ed.slot} (${ed.story_count})`
}

const handleOnlineStatus = () => {
  isOffline.value = !navigator.onLine
}

watch(topicSlug, () => {
  activeLensId.value = null
  fetchLenses()
  fetchBriefing()
})

watch(
  [() => route.query.date, () => route.query.slot, activeLensId, preferredLanguage],
  () => {
    fetchBriefing()
  }
)

onMounted(() => {
  fetchLanguages()
  fetchLenses()
  fetchBriefing()
  window.addEventListener('online', handleOnlineStatus)
  window.addEventListener('offline', handleOnlineStatus)
})

onUnmounted(() => {
  window.removeEventListener('online', handleOnlineStatus)
  window.removeEventListener('offline', handleOnlineStatus)
})
</script>

<template>
  <div class="container briefing-container">
    <!-- Offline notice -->
    <div v-if="isOffline" class="status-banner status-offline">
      Offline mode — displaying cached briefing data.
    </div>

    <!-- Masthead -->
    <header class="briefing-masthead">
      <div class="masthead-top">
        <div>
          <h1 class="masthead-title">
            {{ edition?.topic_name || topicSlug }}
          </h1>
          <p v-if="edition" class="masthead-meta">
            <span>{{ formatEditionDate(edition.edition_date) }}</span>
            <span class="dot">·</span>
            <span>{{ edition.slot }} edition</span>
            <span class="dot">·</span>
            <span>{{ edition.story_count }} stories from {{ edition.source_count }} sources</span>
          </p>
          <p v-else-if="isFallbackMode" class="masthead-meta">
            Live clustered stories · No scheduled daily edition published yet
          </p>
        </div>

        <!-- Time Travel & Export actions -->
        <div class="masthead-actions">
          <div v-if="editionsList.length > 1 && edition" class="time-travel">
            <button
              type="button"
              class="icon-btn"
              title="Older edition"
              :disabled="!hasOlderEdition"
              @click="selectEdition(editionsList[currentEditionIndex + 1])"
            >
              ‹
            </button>
            <select
              class="edition-select"
              :value="edition.id"
              aria-label="Select edition date"
              @change="onEditionSelectChange"
            >
              <option v-for="ed in editionsList" :key="ed.id" :value="ed.id">
                {{ formatEditionOption(ed) }}
              </option>
            </select>
            <button
              type="button"
              class="icon-btn"
              title="Newer edition"
              :disabled="!hasNewerEdition"
              @click="selectEdition(editionsList[currentEditionIndex - 1])"
            >
              ›
            </button>
          </div>

          <div v-if="edition" class="export-links">
            <a :href="apiUrl('/feed.xml')" target="_blank" rel="noopener" class="chip-link" title="Subscribe via RSS">
              RSS
            </a>
            <a :href="apiUrl('/edition.json')" target="_blank" rel="noopener" class="chip-link" title="Raw Edition JSON">
              JSON
            </a>
          </div>

          <button
            v-if="isLoggedIn"
            type="button"
            class="btn btn-sm btn-outline"
            :disabled="generating"
            @click="generateEditionNow"
          >
            {{ generating ? 'Generating…' : edition ? 'Refresh Edition' : 'Generate Edition' }}
          </button>
        </div>
      </div>

      <!-- Reading Controls Toolbar -->
      <div class="controls-bar">
        <div class="segmented" role="group" aria-label="Reading depth">
          <button
            type="button"
            :class="{ active: readingDepth === 'headlines' }"
            @click="readingDepth = 'headlines'"
          >
            Headlines
          </button>
          <button
            type="button"
            :class="{ active: readingDepth === 'brief' }"
            @click="readingDepth = 'brief'"
          >
            Brief
          </button>
          <button
            type="button"
            :class="{ active: readingDepth === 'full' }"
            @click="readingDepth = 'full'"
          >
            Full
          </button>
        </div>

        <div class="toolbar-right">
          <select
            v-if="languages.length > 0 && edition"
            v-model="preferredLanguage"
            class="lang-select"
            aria-label="Reading language"
            title="Translate briefing into your preferred language"
          >
            <option value="">Original ({{ (edition.language || 'en').toUpperCase() }})</option>
            <option v-for="l in languages" :key="l.code" :value="l.code">
              {{ l.name }}
            </option>
          </select>

          <div class="font-controls" role="group" aria-label="Text size">
            <button type="button" class="tool-btn" title="Smaller text" :disabled="fontSize === 'sm'" @click="stepFontSize(-1)">
              A-
            </button>
            <button type="button" class="tool-btn" title="Larger text" :disabled="fontSize === 'xl'" @click="stepFontSize(1)">
              A+
            </button>
          </div>

          <button
            type="button"
            class="tool-btn"
            :class="{ active: hideRead }"
            @click="hideRead = !hideRead"
          >
            {{ hideRead ? 'Unread only' : 'All stories' }}
          </button>

          <button
            type="button"
            class="tool-btn"
            :class="{ active: showMutedPanel || mutedKeywords.length > 0 }"
            @click="showMutedPanel = !showMutedPanel"
          >
            Filters{{ mutedKeywords.length ? ` (${mutedKeywords.length})` : '' }}
          </button>
        </div>
      </div>

      <!-- Semantic Lenses Bar (EmBird Preference Vectors applied to the daily briefing) -->
      <div v-if="lenses.length > 0 && edition" class="lens-bar" role="group" aria-label="Semantic lenses">
        <span class="lens-label">Lens:</span>
        <button
          type="button"
          class="lens-pill"
          :class="{ active: activeLensId === null }"
          @click="activeLensId = null"
        >
          Editorial
        </button>
        <button
          v-for="lens in lenses"
          :key="lens.id"
          type="button"
          class="lens-pill"
          :class="{ active: activeLensId === lens.id }"
          :title="lens.description"
          @click="activeLensId = activeLensId === lens.id ? null : lens.id"
        >
          {{ lens.title }}
        </button>
      </div>

      <!-- Collapsible Local Mute Filters -->
      <div v-if="showMutedPanel" class="mute-panel">
        <form class="mute-form" @submit.prevent="handleAddMute">
          <input
            v-model="newMuteWord"
            type="text"
            class="mute-input"
            placeholder="Mute a keyword or topic locally (e.g. crypto, sports)..."
          />
          <button type="submit" class="btn btn-sm btn-primary">Mute</button>
        </form>
        <div v-if="mutedKeywords.length" class="mute-chips">
          <span v-for="kw in mutedKeywords" :key="kw" class="mute-chip">
            {{ kw }}
            <button type="button" aria-label="Remove filter" @click="removeMutedKeyword(kw)">×</button>
          </span>
        </div>
        <p v-else class="mute-hint">
          Muted words are stored only in your browser—no account or tracking required.
        </p>
      </div>

      <!-- Reading Progress Bar -->
      <div v-if="!loading && unmutedStories.length > 0" class="progress-row">
        <div class="progress-track">
          <div class="progress-fill" :style="{ width: `${progressPercent}%` }"></div>
        </div>
        <span class="progress-label">{{ readCount }} / {{ unmutedStories.length }} read</span>
        <button
          v-if="!isAllCaughtUp"
          type="button"
          class="mark-all-btn"
          @click="markAllRead(unmutedStories)"
        >
          Mark all read
        </button>
      </div>
    </header>

    <!-- Admin generation error -->
    <div v-if="generateError" class="alert mb-3">
      <strong>Edition generation failed:</strong> {{ generateError }}
    </div>

    <!-- Fallback notice -->
    <div v-if="!loading && isFallbackMode" class="status-banner">
      <span>Showing live clustered stories. Generate a daily edition for synthesized neutral summaries, highlights, and perspectives.</span>
    </div>

    <!-- Muted stories notice -->
    <div v-if="!loading && mutedCount > 0" class="muted-notice">
      <span>{{ mutedCount }} stor{{ mutedCount === 1 ? 'y' : 'ies' }} hidden by your keyword filters.</span>
      <button type="button" class="link-btn" @click="showHiddenMuted = !showHiddenMuted">
        {{ showHiddenMuted ? 'Hide filtered' : 'Show anyway' }}
      </button>
    </div>

    <!-- Loading / Error / Empty -->
    <div v-if="loading" class="loading-container">
      <div class="spinner"></div>
      <p class="text-muted">Loading briefing…</p>
    </div>

    <div v-else-if="error" class="alert">
      <strong>Error:</strong> {{ error }}
    </div>

    <div v-else-if="visibleStories.length === 0" class="caught-up-card">
      <template v-if="isAllCaughtUp && hideRead">
        <div class="caught-up-icon">✓</div>
        <h2>You’re all caught up</h2>
        <p class="text-muted">
          You’ve read all {{ unmutedStories.length }} stories in this edition.
        </p>
        <button type="button" class="btn btn-sm btn-outline mt-2" @click="hideRead = false">
          Show read stories
        </button>
      </template>
      <template v-else>
        <h2>No stories in this briefing yet</h2>
        <p class="text-muted">
          Add RSS sources in Settings or wait for the next crawl cycle.
        </p>
      </template>
    </div>

    <!-- Stories List -->
    <div v-else class="stories-stack">
      <StoryCard
        v-for="story in visibleStories"
        :key="story.cluster_key || story.id"
        :story="story"
        :depth="readingDepth"
        :is-read="isRead(story)"
        @toggle-read="toggleRead"
        @mark-read="markRead"
        @select-date="selectDateFromTimeline"
      />

      <!-- Calm "Caught Up" Footer -->
      <div v-if="isAllCaughtUp" class="caught-up-card">
        <div class="caught-up-icon">✓</div>
        <h2>You’re all caught up</h2>
        <p class="text-muted">
          That’s everything for this edition—no endless feed. Check back at the next scheduled update.
        </p>
      </div>
    </div>
  </div>
</template>

<style scoped>
.briefing-container {
  max-width: 820px;
}

.briefing-masthead {
  margin-bottom: 1.5rem;
  display: flex;
  flex-direction: column;
  gap: 0.9rem;
}

.masthead-top {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 1rem;
  flex-wrap: wrap;
}

.masthead-title {
  font-size: 1.85rem;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.2;
  margin: 0;
  text-transform: capitalize;
}

.masthead-meta {
  margin-top: 0.3rem;
  font-size: 0.86rem;
  color: var(--text-muted);
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
  align-items: center;
}

.dot {
  opacity: 0.5;
}

.masthead-actions {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  flex-wrap: wrap;
}

.time-travel {
  display: inline-flex;
  align-items: center;
  border: 1px solid var(--border-color);
  border-radius: 6px;
  background: var(--surface-color);
  overflow: hidden;
}

.icon-btn {
  background: none;
  border: none;
  color: var(--text-color);
  padding: 0.3rem 0.55rem;
  font-size: 1rem;
  cursor: pointer;
}

.icon-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

.edition-select {
  border: none;
  border-left: 1px solid var(--border-color);
  border-right: 1px solid var(--border-color);
  background: transparent;
  color: var(--text-color);
  font-size: 0.8rem;
  padding: 0.35rem 0.5rem;
  cursor: pointer;
}

.export-links {
  display: inline-flex;
  gap: 0.35rem;
}

.chip-link {
  font-size: 0.75rem;
  font-weight: 600;
  padding: 0.3rem 0.55rem;
  border: 1px solid var(--border-color);
  border-radius: 6px;
  background: var(--surface-color);
  color: var(--text-muted);
}

.chip-link:hover {
  color: var(--text-color);
  border-color: var(--primary-color);
}

/* Controls Toolbar */
.controls-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  flex-wrap: wrap;
  padding: 0.55rem 0.75rem;
  background: var(--surface-color);
  border: 1px solid var(--border-color);
  border-radius: 8px;
}

.segmented {
  display: inline-flex;
  background: var(--bg-color);
  border-radius: 6px;
  padding: 2px;
  gap: 2px;
}

.segmented button {
  background: transparent;
  border: none;
  color: var(--text-muted);
  font-size: 0.8rem;
  font-weight: 500;
  padding: 0.3rem 0.65rem;
  border-radius: 5px;
  cursor: pointer;
  transition: all 0.15s ease;
}

.segmented button.active {
  background: var(--surface-color);
  color: var(--text-color);
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
}

.toolbar-right {
  display: flex;
  align-items: center;
  gap: 0.45rem;
  flex-wrap: wrap;
}

.font-controls {
  display: inline-flex;
  gap: 0.25rem;
}

.tool-btn {
  background: transparent;
  border: 1px solid var(--border-color);
  color: var(--text-muted);
  font-size: 0.78rem;
  font-weight: 500;
  padding: 0.28rem 0.55rem;
  border-radius: 6px;
  cursor: pointer;
}

.tool-btn:hover:not(:disabled),
.tool-btn.active {
  color: var(--text-color);
  border-color: var(--primary-color);
  background: var(--bg-color);
}

.tool-btn:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

.lang-select {
  background: transparent;
  border: 1px solid var(--border-color);
  color: var(--text-color);
  font-size: 0.78rem;
  font-weight: 500;
  padding: 0.26rem 0.45rem;
  border-radius: 6px;
  cursor: pointer;
}

.lens-bar {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  flex-wrap: wrap;
}

.lens-label {
  font-size: 0.76rem;
  font-weight: 600;
  color: var(--text-muted);
  text-transform: uppercase;
  letter-spacing: 0.05em;
  margin-right: 0.15rem;
}

.lens-pill {
  background: var(--surface-color);
  border: 1px solid var(--border-color);
  color: var(--text-muted);
  font-size: 0.78rem;
  font-weight: 500;
  padding: 0.22rem 0.65rem;
  border-radius: 999px;
  cursor: pointer;
  transition: all 0.15s ease;
}

.lens-pill:hover {
  color: var(--text-color);
  border-color: var(--primary-color);
}

.lens-pill.active {
  background: var(--primary-color);
  border-color: var(--primary-color);
  color: var(--surface-color);
}

/* Mute Panel */
.mute-panel {
  background: var(--surface-color);
  border: 1px solid var(--border-color);
  border-radius: 8px;
  padding: 0.75rem;
  display: flex;
  flex-direction: column;
  gap: 0.6rem;
}

.mute-form {
  display: flex;
  gap: 0.5rem;
}

.mute-input {
  flex: 1;
  padding: 0.4rem 0.65rem;
  border: 1px solid var(--border-color);
  border-radius: 6px;
  background: var(--bg-color);
  color: var(--text-color);
  font-size: 0.85rem;
}

.mute-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 0.4rem;
}

.mute-chip {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  font-size: 0.78rem;
  padding: 0.2rem 0.55rem;
  background: var(--bg-color);
  border: 1px solid var(--border-color);
  border-radius: 999px;
  color: var(--text-color);
}

.mute-chip button {
  background: none;
  border: none;
  color: var(--text-muted);
  cursor: pointer;
  font-size: 0.95rem;
  line-height: 1;
}

.mute-hint {
  margin: 0;
  font-size: 0.78rem;
  color: var(--text-muted);
}

/* Progress Row */
.progress-row {
  display: flex;
  align-items: center;
  gap: 0.75rem;
}

.progress-track {
  flex: 1;
  height: 4px;
  background: var(--border-color);
  border-radius: 999px;
  overflow: hidden;
}

.progress-fill {
  height: 100%;
  background: var(--primary-color);
  transition: width 0.25s ease;
}

.progress-label {
  font-size: 0.78rem;
  color: var(--text-muted);
  white-space: nowrap;
}

.mark-all-btn,
.link-btn {
  background: none;
  border: none;
  padding: 0;
  font-size: 0.78rem;
  color: var(--primary-color);
  text-decoration: underline;
  cursor: pointer;
  white-space: nowrap;
}

/* Banners */
.status-banner {
  background: var(--surface-color);
  border: 1px solid var(--border-color);
  border-left: 3px solid var(--primary-color);
  border-radius: 6px;
  padding: 0.65rem 0.9rem;
  font-size: 0.84rem;
  color: var(--secondary-color);
  margin-bottom: 1rem;
}

.muted-notice {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 0.8rem;
  color: var(--text-muted);
  margin-bottom: 0.85rem;
  padding: 0.45rem 0.75rem;
  background: var(--surface-color);
  border: 1px dashed var(--border-color);
  border-radius: 6px;
}

.stories-stack {
  display: flex;
  flex-direction: column;
  gap: 0.85rem;
}

.caught-up-card {
  text-align: center;
  background: var(--surface-color);
  border: 1px solid var(--border-color);
  border-radius: 10px;
  padding: 2.25rem 1.5rem;
  margin-top: 0.5rem;
}

.caught-up-icon {
  width: 40px;
  height: 40px;
  border-radius: 50%;
  background: var(--primary-color);
  color: var(--surface-color);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 1.2rem;
  font-weight: 700;
  margin-bottom: 0.75rem;
}

.caught-up-card h2 {
  font-size: 1.2rem;
  margin-bottom: 0.35rem;
}

.loading-container {
  text-align: center;
  padding: 3rem 1rem;
}

@media (max-width: 640px) {
  .masthead-title {
    font-size: 1.5rem;
  }

  .controls-bar {
    padding: 0.5rem;
  }
}
</style>
