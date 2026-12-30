<script setup>
import { ref, onMounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTopicApi } from '../composables/useTopicApi'
import { useReaderPrefs } from '../composables/useReaderPrefs'
import StoryCard from '../components/StoryCard.vue'

const route = useRoute()
const router = useRouter()
const { topicSlug, apiUrl, topicPath } = useTopicApi()
const { isRead, markRead, toggleRead, preferredLanguage } = useReaderPrefs()

const story = ref(null)
const loading = ref(true)
const error = ref(null)

const fetchStory = async () => {
  loading.value = true
  error.value = null
  try {
    const query = preferredLanguage.value ? `?lang=${encodeURIComponent(preferredLanguage.value)}` : ''
    const res = await fetch(apiUrl(`/stories/${route.params.id}${query}`))
    if (!res.ok) {
      const data = await res.json().catch(() => ({}))
      throw new Error(data.detail || 'Story not found')
    }
    story.value = await res.json()
    markRead(story.value)
  } catch (err) {
    error.value = err.message
  } finally {
    loading.value = false
  }
}

const goToDate = (dateStr) => {
  if (dateStr) {
    router.push({ path: topicPath('/'), query: { date: dateStr } })
  }
}

watch([topicSlug, () => route.params.id, preferredLanguage], fetchStory)

onMounted(fetchStory)
</script>

<template>
  <div class="container story-detail-container">
    <div class="back-row">
      <router-link :to="topicPath('/')" class="back-link">← Back to Briefing</router-link>
    </div>

    <div v-if="loading" class="loading-container">
      <div class="spinner"></div>
      <p class="text-muted">Loading story…</p>
    </div>

    <div v-else-if="error" class="alert">
      <strong>Error:</strong> {{ error }}
    </div>

    <StoryCard
      v-else-if="story"
      :story="story"
      depth="full"
      :is-read="isRead(story)"
      :force-expanded="true"
      @toggle-read="toggleRead"
      @mark-read="markRead"
      @select-date="goToDate"
    />
  </div>
</template>

<style scoped>
.story-detail-container {
  max-width: 820px;
}

.back-row {
  margin-bottom: 1rem;
}

.back-link {
  font-size: 0.88rem;
  font-weight: 500;
  color: var(--text-muted);
}

.back-link:hover {
  color: var(--text-color);
}

.loading-container {
  text-align: center;
  padding: 3rem 1rem;
}
</style>
