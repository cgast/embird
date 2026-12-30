<script setup>
import { ref, computed, watch } from 'vue'
import { useTopicApi } from '../composables/useTopicApi'

const props = defineProps({
  story: { type: Object, required: true },
  depth: { type: String, default: 'brief' }, // 'headlines' | 'brief' | 'full'
  isRead: { type: Boolean, default: false },
  forceExpanded: { type: Boolean, default: false },
})

const emit = defineEmits(['toggle-read', 'mark-read', 'select-date'])

const { topicPath } = useTopicApi()

const localExpanded = ref(props.forceExpanded || props.depth === 'full')
const imageFailed = ref(false)
const copied = ref(false)

watch(
  () => props.depth,
  (newDepth) => {
    if (!props.forceExpanded) {
      localExpanded.value = newDepth === 'full'
    }
  }
)

const isExpanded = computed(() => props.forceExpanded || localExpanded.value)

const showSummary = computed(() => {
  if (isExpanded.value) return true
  return props.depth !== 'headlines'
})

const hasDeepContent = computed(() => {
  const s = props.story
  return Boolean(
    (s.talking_points && s.talking_points.length) ||
      (s.perspectives && s.perspectives.length) ||
      s.background ||
      (s.quote && s.quote.text) ||
      (s.timeline && s.timeline.length) ||
      (s.citations && s.citations.length)
  )
})

const formattedRank = computed(() => String(props.story.rank || 0).padStart(2, '0'))

const groupedCitations = computed(() => {
  const groups = new Map()
  for (const cite of props.story.citations || []) {
    const key = cite.domain || cite.publisher || 'source'
    if (!groups.has(key)) {
      groups.set(key, {
        domain: cite.domain || key,
        publisher: cite.publisher || cite.domain || 'Source',
        items: [],
      })
    }
    groups.get(key).items.push(cite)
  }
  return Array.from(groups.values())
})

const toggleExpand = () => {
  if (props.forceExpanded) return
  localExpanded.value = !localExpanded.value
  if (localExpanded.value && !props.isRead) {
    emit('mark-read', props.story)
  }
}

const onToggleRead = (event) => {
  event.stopPropagation()
  emit('toggle-read', props.story)
}

const copyLink = async (event) => {
  event.stopPropagation()
  const url = `${window.location.origin}${topicPath(`/story/${props.story.id}`)}`
  try {
    await navigator.clipboard.writeText(url)
    copied.value = true
    setTimeout(() => {
      copied.value = false
    }, 1800)
  } catch {
    // Clipboard unavailable
  }
}

const formatRelativeTime = (dateString) => {
  if (!dateString) return ''
  const date = new Date(dateString)
  if (Number.isNaN(date.getTime())) return ''
  const diffMs = Date.now() - date.getTime()
  const diffMins = Math.floor(diffMs / 60000)
  const diffHours = Math.floor(diffMs / 3600000)
  const diffDays = Math.floor(diffMs / 86400000)
  if (diffMins < 1) return 'just now'
  if (diffMins < 60) return `${diffMins}m ago`
  if (diffHours < 24) return `${diffHours}h ago`
  if (diffDays < 7) return `${diffDays}d ago`
  return date.toLocaleDateString()
}

const publisherInitial = (name) => {
  const clean = (name || '?').trim()
  return clean ? clean[0].toUpperCase() : '?'
}
</script>

<template>
  <article
    class="story-card"
    :class="{
      'story-read': isRead && !forceExpanded,
      'story-expanded': isExpanded,
    }"
  >
    <!-- Clickable editorial summary header -->
    <div class="story-header" @click="toggleExpand">
      <div class="story-gutter">
        <span class="story-rank">{{ formattedRank }}</span>
        <button
          class="read-btn"
          :class="{ checked: isRead }"
          :title="isRead ? 'Mark as unread' : 'Mark as read'"
          :aria-label="isRead ? 'Mark as unread' : 'Mark as read'"
          @click="onToggleRead"
        >
          <svg
            v-if="isRead"
            width="14"
            height="14"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2.5"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <polyline points="20 6 9 17 4 12"></polyline>
          </svg>
        </button>
      </div>

      <div class="story-body">
        <div class="story-meta-row">
          <span v-if="story.category_tag" class="pill pill-category">{{ story.category_tag }}</span>
          <span v-if="story.is_developing" class="pill pill-developing">Developing</span>
          <span v-if="story.lens_score != null" class="pill pill-lens">
            Lens match {{ Math.round(story.lens_score * 100) }}%
          </span>
          <span v-if="story.translated_to" class="pill pill-category">
            Translated ({{ story.translated_to.toUpperCase() }})
          </span>
          <span class="meta-sources">
            {{ story.source_count || 1 }} source{{ (story.source_count || 1) !== 1 ? 's' : '' }}
            · {{ story.article_count || 0 }} article{{ (story.article_count || 0) !== 1 ? 's' : '' }}
          </span>
        </div>

        <div class="story-headline-row">
          <div class="story-headline-text">
            <h2 class="story-headline">{{ story.headline }}</h2>
            <p v-if="showSummary && story.short_summary" class="story-summary">
              {{ story.short_summary }}
            </p>
          </div>
          <img
            v-if="story.image_url && !imageFailed && showSummary"
            :src="story.image_url"
            :alt="story.headline"
            class="story-thumb"
            loading="lazy"
            @error="imageFailed = true"
          />
        </div>
      </div>

      <div v-if="!forceExpanded && hasDeepContent" class="story-chevron" :class="{ open: isExpanded }">
        <svg
          width="18"
          height="18"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
          stroke-linecap="round"
          stroke-linejoin="round"
        >
          <polyline points="6 9 12 15 18 9"></polyline>
        </svg>
      </div>
    </div>

    <!-- Progressive-depth expanded briefing -->
    <div v-if="isExpanded && hasDeepContent" class="story-details">
      <!-- Highlights / Talking Points -->
      <section v-if="story.talking_points && story.talking_points.length" class="detail-section">
        <h3 class="section-label">Highlights</h3>
        <ul class="highlights-list">
          <li v-for="(point, idx) in story.talking_points" :key="idx">{{ point }}</li>
        </ul>
      </section>

      <!-- Perspectives -->
      <section v-if="story.perspectives && story.perspectives.length" class="detail-section">
        <h3 class="section-label">Perspectives</h3>
        <div class="perspectives-grid">
          <div v-for="(p, idx) in story.perspectives" :key="idx" class="perspective-card">
            <div class="perspective-source">{{ p.source }}</div>
            <p class="perspective-text">{{ p.viewpoint }}</p>
          </div>
        </div>
      </section>

      <!-- Notable Quote -->
      <section v-if="story.quote && story.quote.text" class="detail-section">
        <blockquote class="story-quote">
          <p>“{{ story.quote.text }}”</p>
          <footer v-if="story.quote.attribution">— {{ story.quote.attribution }}</footer>
        </blockquote>
      </section>

      <!-- Background / Historical Context -->
      <section v-if="story.background" class="detail-section">
        <h3 class="section-label">Background</h3>
        <p class="background-text">{{ story.background }}</p>
      </section>

      <!-- Developing Story Timeline -->
      <section v-if="story.timeline && story.timeline.length" class="detail-section">
        <h3 class="section-label">Previous Coverage Timeline</h3>
        <ol class="timeline-list">
          <li v-for="(entry, idx) in story.timeline" :key="idx" class="timeline-item">
            <button
              class="timeline-date"
              type="button"
              @click="$emit('select-date', entry.date)"
            >
              {{ entry.date }}
            </button>
            <div class="timeline-content">
              <div class="timeline-headline">{{ entry.headline }}</div>
              <p v-if="entry.summary" class="timeline-summary">{{ entry.summary }}</p>
            </div>
          </li>
        </ol>
      </section>

      <!-- Cited Sources -->
      <section v-if="groupedCitations.length" class="detail-section">
        <div class="sources-header">
          <h3 class="section-label">
            Sources ({{ groupedCitations.length }} publisher{{ groupedCitations.length !== 1 ? 's' : '' }})
          </h3>
          <div class="story-actions">
            <router-link :to="topicPath(`/story/${story.id}`)" class="action-link" @click.stop>
              Permalink
            </router-link>
            <button type="button" class="action-link" @click="copyLink">
              {{ copied ? 'Copied' : 'Copy link' }}
            </button>
          </div>
        </div>
        <div class="sources-grid">
          <div v-for="group in groupedCitations" :key="group.domain" class="source-group">
            <div class="source-group-head">
              <span class="source-avatar">{{ publisherInitial(group.publisher) }}</span>
              <span class="source-publisher">{{ group.publisher }}</span>
              <span class="source-domain">{{ group.domain }}</span>
            </div>
            <ul class="source-links">
              <li v-for="(cite, cIdx) in group.items" :key="cIdx">
                <a
                  :href="cite.url"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="source-article-link"
                >
                  {{ cite.title }}
                </a>
                <span v-if="cite.published_at" class="source-time">
                  · {{ formatRelativeTime(cite.published_at) }}
                </span>
              </li>
            </ul>
          </div>
        </div>
      </section>
    </div>
  </article>
</template>

<style scoped>
.story-card {
  background: var(--surface-color);
  border: 1px solid var(--border-color);
  border-radius: 10px;
  transition: border-color 0.2s ease, opacity 0.2s ease, box-shadow 0.2s ease;
  overflow: hidden;
}

.story-card:hover {
  border-color: var(--secondary-color);
}

.story-card.story-expanded {
  border-color: var(--primary-color);
  box-shadow: var(--shadow);
}

.story-card.story-read {
  opacity: 0.68;
}

.story-card.story-read:hover,
.story-card.story-read.story-expanded {
  opacity: 1;
}

.story-header {
  display: flex;
  align-items: flex-start;
  gap: 0.85rem;
  padding: 1.15rem 1.25rem;
  cursor: pointer;
}

.story-gutter {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 0.45rem;
  flex-shrink: 0;
  padding-top: 0.1rem;
}

.story-rank {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.78rem;
  font-weight: 600;
  color: var(--text-muted);
  letter-spacing: 0.03em;
}

.read-btn {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  border: 1.5px solid var(--border-color);
  background: transparent;
  color: var(--surface-color);
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: all 0.15s ease;
}

.read-btn:hover {
  border-color: var(--primary-color);
}

.read-btn.checked {
  background: var(--primary-color);
  border-color: var(--primary-color);
  color: var(--surface-color);
}

.story-body {
  flex: 1;
  min-width: 0;
}

.story-meta-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem;
  margin-bottom: 0.4rem;
}

.pill {
  display: inline-block;
  font-size: 0.72rem;
  font-weight: 600;
  padding: 0.12rem 0.5rem;
  border-radius: 999px;
  letter-spacing: 0.02em;
}

.pill-category {
  background: var(--bg-color);
  color: var(--text-color);
  border: 1px solid var(--border-color);
}

.pill-developing {
  background: var(--primary-color);
  color: var(--surface-color);
}

.pill-lens {
  background: transparent;
  color: var(--primary-color);
  border: 1px solid var(--primary-color);
}

.meta-sources {
  font-size: 0.78rem;
  color: var(--text-muted);
}

.story-headline-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 1rem;
}

.story-headline-text {
  flex: 1;
  min-width: 0;
}

.story-headline {
  font-size: calc(1.12rem * var(--reader-scale, 1));
  font-weight: 650;
  line-height: 1.35;
  color: var(--text-color);
  margin: 0;
}

.story-summary {
  margin-top: 0.45rem;
  font-size: calc(0.95rem * var(--reader-scale, 1));
  line-height: 1.62;
  color: var(--secondary-color);
}

.story-thumb {
  width: 96px;
  height: 72px;
  object-fit: cover;
  border-radius: 6px;
  border: 1px solid var(--border-color);
  flex-shrink: 0;
}

.story-chevron {
  color: var(--text-muted);
  flex-shrink: 0;
  margin-top: 0.25rem;
  transition: transform 0.2s ease;
}

.story-chevron.open {
  transform: rotate(180deg);
  color: var(--text-color);
}

/* Expanded Briefing Sections */
.story-details {
  border-top: 1px solid var(--border-color);
  padding: 1.1rem 1.25rem 1.25rem 3.3rem;
  display: flex;
  flex-direction: column;
  gap: 1.15rem;
  background: var(--bg-color);
}

.detail-section {
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
}

.section-label {
  font-size: 0.74rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.07em;
  color: var(--text-muted);
  margin: 0;
}

.highlights-list {
  margin: 0;
  padding-left: 1.15rem;
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  font-size: calc(0.93rem * var(--reader-scale, 1));
  line-height: 1.55;
  color: var(--text-color);
}

.perspectives-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 0.75rem;
}

.perspective-card {
  background: var(--surface-color);
  border: 1px solid var(--border-color);
  border-radius: 8px;
  padding: 0.75rem 0.9rem;
}

.perspective-source {
  font-size: 0.8rem;
  font-weight: 700;
  color: var(--text-color);
  margin-bottom: 0.25rem;
}

.perspective-text {
  font-size: calc(0.88rem * var(--reader-scale, 1));
  line-height: 1.5;
  color: var(--secondary-color);
  margin: 0;
}

.story-quote {
  margin: 0;
  padding: 0.75rem 1rem;
  border-left: 3px solid var(--primary-color);
  background: var(--surface-color);
  border-radius: 0 6px 6px 0;
}

.story-quote p {
  font-style: italic;
  font-size: calc(0.94rem * var(--reader-scale, 1));
  color: var(--text-color);
  margin: 0;
}

.story-quote footer {
  margin-top: 0.35rem;
  font-size: 0.8rem;
  color: var(--text-muted);
}

.background-text {
  margin: 0;
  font-size: calc(0.9rem * var(--reader-scale, 1));
  line-height: 1.58;
  color: var(--secondary-color);
}

/* Timeline */
.timeline-list {
  list-style: none;
  margin: 0;
  padding: 0;
  border-left: 2px solid var(--border-color);
  padding-left: 0.9rem;
  display: flex;
  flex-direction: column;
  gap: 0.65rem;
}

.timeline-item {
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
}

.timeline-date {
  align-self: flex-start;
  background: none;
  border: none;
  padding: 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.75rem;
  font-weight: 600;
  color: var(--primary-color);
  cursor: pointer;
  text-decoration: underline;
}

.timeline-headline {
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--text-color);
}

.timeline-summary {
  margin: 0;
  font-size: 0.82rem;
  color: var(--text-muted);
}

/* Sources */
.sources-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.5rem;
}

.story-actions {
  display: flex;
  gap: 0.75rem;
  align-items: center;
}

.action-link {
  background: none;
  border: none;
  padding: 0;
  font-size: 0.78rem;
  color: var(--text-muted);
  cursor: pointer;
  text-decoration: underline;
}

.action-link:hover {
  color: var(--text-color);
}

.sources-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 0.65rem;
}

.source-group {
  background: var(--surface-color);
  border: 1px solid var(--border-color);
  border-radius: 8px;
  padding: 0.65rem 0.8rem;
}

.source-group-head {
  display: flex;
  align-items: center;
  gap: 0.45rem;
  margin-bottom: 0.35rem;
}

.source-avatar {
  width: 20px;
  height: 20px;
  border-radius: 4px;
  background: var(--primary-color);
  color: var(--surface-color);
  font-size: 0.72rem;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.source-publisher {
  font-size: 0.82rem;
  font-weight: 650;
  color: var(--text-color);
}

.source-domain {
  font-size: 0.74rem;
  color: var(--text-muted);
  margin-left: auto;
}

.source-links {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
}

.source-article-link {
  font-size: 0.83rem;
  line-height: 1.35;
  color: var(--text-color);
  text-decoration: none;
}

.source-article-link:hover {
  text-decoration: underline;
}

.source-time {
  font-size: 0.74rem;
  color: var(--text-muted);
}

@media (max-width: 768px) {
  .story-header {
    padding: 0.9rem 0.95rem;
    gap: 0.6rem;
  }

  .story-details {
    padding: 0.95rem 0.95rem 1.05rem 1rem;
  }

  .story-thumb {
    width: 72px;
    height: 56px;
  }
}
</style>
