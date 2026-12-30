import { ref, watch } from 'vue'

const STORAGE_KEYS = {
  depth: 'embird_reader_depth',
  fontSize: 'embird_reader_font_size',
  muted: 'embird_reader_muted_keywords',
  read: 'embird_reader_read_stories',
  hiddenTopics: 'embird_reader_hidden_topics',
  topicOrder: 'embird_reader_topic_order',
  hideRead: 'embird_reader_hide_read',
  preferredLanguage: 'embird_reader_language',
}

function loadJson(key, fallback) {
  try {
    const raw = localStorage.getItem(key)
    return raw ? JSON.parse(raw) : fallback
  } catch {
    return fallback
  }
}

// Shared reactive singleton state across all views/components
const readingDepth = ref(localStorage.getItem(STORAGE_KEYS.depth) || 'brief') // 'headlines' | 'brief' | 'full'
const fontSize = ref(localStorage.getItem(STORAGE_KEYS.fontSize) || 'md') // 'sm' | 'md' | 'lg' | 'xl'
const mutedKeywords = ref(loadJson(STORAGE_KEYS.muted, []))
const readStoryKeys = ref(new Set(loadJson(STORAGE_KEYS.read, [])))
const hiddenTopics = ref(new Set(loadJson(STORAGE_KEYS.hiddenTopics, [])))
const topicOrder = ref(loadJson(STORAGE_KEYS.topicOrder, []))
const hideRead = ref(localStorage.getItem(STORAGE_KEYS.hideRead) === 'true')
const preferredLanguage = ref(localStorage.getItem(STORAGE_KEYS.preferredLanguage) || '')

const FONT_SCALE_MAP = {
  sm: '0.92',
  md: '1',
  lg: '1.1',
  xl: '1.2',
}

function applyFontScale(size) {
  if (typeof document !== 'undefined') {
    document.documentElement.style.setProperty('--reader-scale', FONT_SCALE_MAP[size] || '1')
    document.documentElement.setAttribute('data-font-size', size || 'md')
  }
}

applyFontScale(fontSize.value)

watch(readingDepth, (val) => {
  localStorage.setItem(STORAGE_KEYS.depth, val)
})

watch(fontSize, (val) => {
  localStorage.setItem(STORAGE_KEYS.fontSize, val)
  applyFontScale(val)
})

watch(
  mutedKeywords,
  (val) => {
    localStorage.setItem(STORAGE_KEYS.muted, JSON.stringify(val))
  },
  { deep: true }
)

watch(hideRead, (val) => {
  localStorage.setItem(STORAGE_KEYS.hideRead, String(val))
})

watch(preferredLanguage, (val) => {
  localStorage.setItem(STORAGE_KEYS.preferredLanguage, val || '')
})

watch(
  topicOrder,
  (val) => {
    localStorage.setItem(STORAGE_KEYS.topicOrder, JSON.stringify(val))
  },
  { deep: true }
)

function persistReadSet() {
  // Cap history at 500 most recent keys to keep localStorage tiny
  const arr = Array.from(readStoryKeys.value).slice(-500)
  localStorage.setItem(STORAGE_KEYS.read, JSON.stringify(arr))
}

function persistHiddenTopics() {
  localStorage.setItem(STORAGE_KEYS.hiddenTopics, JSON.stringify(Array.from(hiddenTopics.value)))
}

export function useReaderPrefs() {
  const storyReadKey = (story) => story.cluster_key || `story:${story.id}`

  const isRead = (story) => readStoryKeys.value.has(storyReadKey(story))

  const markRead = (story) => {
    const key = storyReadKey(story)
    if (!readStoryKeys.value.has(key)) {
      const next = new Set(readStoryKeys.value)
      next.add(key)
      readStoryKeys.value = next
      persistReadSet()
    }
  }

  const toggleRead = (story) => {
    const key = storyReadKey(story)
    const next = new Set(readStoryKeys.value)
    if (next.has(key)) {
      next.delete(key)
    } else {
      next.add(key)
    }
    readStoryKeys.value = next
    persistReadSet()
  }

  const markAllRead = (stories) => {
    const next = new Set(readStoryKeys.value)
    for (const s of stories) {
      next.add(storyReadKey(s))
    }
    readStoryKeys.value = next
    persistReadSet()
  }

  const clearReadHistory = () => {
    readStoryKeys.value = new Set()
    persistReadSet()
  }

  const addMutedKeyword = (raw) => {
    const cleaned = (raw || '').trim().toLowerCase()
    if (!cleaned || mutedKeywords.value.includes(cleaned)) return false
    mutedKeywords.value = [...mutedKeywords.value, cleaned]
    return true
  }

  const removeMutedKeyword = (kw) => {
    mutedKeywords.value = mutedKeywords.value.filter((k) => k !== kw)
  }

  const isStoryMuted = (story) => {
    if (!mutedKeywords.value.length) return false
    const haystack = [
      story.headline || '',
      story.short_summary || '',
      story.category_tag || '',
      ...(story.talking_points || []),
    ]
      .join(' ')
      .toLowerCase()
    return mutedKeywords.value.some((kw) => haystack.includes(kw))
  }

  const toggleTopicVisibility = (slug) => {
    const next = new Set(hiddenTopics.value)
    if (next.has(slug)) {
      next.delete(slug)
    } else {
      next.add(slug)
    }
    hiddenTopics.value = next
    persistHiddenTopics()
  }

  const isTopicHidden = (slug) => hiddenTopics.value.has(slug)

  const moveTopicOrder = (slugs, slug, direction) => {
    const list = [...slugs]
    const idx = list.indexOf(slug)
    if (idx === -1) return
    const target = idx + direction
    if (target < 0 || target >= list.length) return
    const [moved] = list.splice(idx, 1)
    list.splice(target, 0, moved)
    topicOrder.value = list
  }

  const orderTopics = (topics) => {
    if (!topics || !topics.length) return []
    const order = topicOrder.value
    if (!order.length) return topics
    const rankMap = new Map(order.map((slug, i) => [slug, i]))
    return [...topics].sort((a, b) => {
      const ra = rankMap.has(a.slug) ? rankMap.get(a.slug) : 9999
      const rb = rankMap.has(b.slug) ? rankMap.get(b.slug) : 9999
      if (ra !== rb) return ra - rb
      return a.name.localeCompare(b.name)
    })
  }

  return {
    readingDepth,
    fontSize,
    mutedKeywords,
    readStoryKeys,
    hiddenTopics,
    topicOrder,
    hideRead,
    preferredLanguage,
    isRead,
    markRead,
    toggleRead,
    markAllRead,
    clearReadHistory,
    addMutedKeyword,
    removeMutedKeyword,
    isStoryMuted,
    toggleTopicVisibility,
    isTopicHidden,
    moveTopicOrder,
    orderTopics,
  }
}
