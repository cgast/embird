<script setup>
import { ref, computed, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import { useReaderPrefs } from './composables/useReaderPrefs'

const route = useRoute()
const { orderTopics, isTopicHidden, toggleTopicVisibility, moveTopicOrder } = useReaderPrefs()

const theme = ref('light')
const mobileMenuOpen = ref(false)
const showTabCustomizer = ref(false)
const topics = ref([])

const topicSlug = computed(() => route.params.topicSlug || 'default')

const fetchTopics = async () => {
  try {
    const response = await fetch('/api/topics')
    if (response.ok) {
      topics.value = await response.json()
    }
  } catch (err) {
    console.error('Error fetching topics:', err)
  }
}

const orderedTopics = computed(() => orderTopics(topics.value))

const visibleTopics = computed(() => {
  const list = orderedTopics.value.filter((t) => !isTopicHidden(t.slug))
  // Always keep at least one visible tab or the currently visited topic
  if (list.length === 0) return orderedTopics.value
  return list
})

const orderedSlugs = computed(() => orderedTopics.value.map((t) => t.slug))

const toggleTheme = () => {
  theme.value = theme.value === 'light' ? 'dark' : 'light'
  document.documentElement.setAttribute('data-theme', theme.value)
  localStorage.setItem('theme', theme.value)
}

onMounted(() => {
  const savedTheme = localStorage.getItem('theme') || 'light'
  theme.value = savedTheme
  document.documentElement.setAttribute('data-theme', savedTheme)
  fetchTopics()
})

const toggleMobileMenu = () => {
  mobileMenuOpen.value = !mobileMenuOpen.value
}
</script>

<template>
  <div id="app">
    <!-- Top Navbar -->
    <nav class="navbar">
      <div class="container navbar-container">
        <router-link to="/" class="navbar-brand">
          <img src="/embird-logo-bird-v2.png" alt="EmBird" class="logo" />
          <img src="/embird-text.svg" alt="embird" class="logo-text" />
        </router-link>

        <!-- Desktop menu -->
        <div class="navbar-menu desktop-menu">
          <router-link
            :to="'/' + topicSlug + '/'"
            :class="{ active: route.name === 'topnews' || route.name === 'story-detail' }"
          >
            Briefing
          </router-link>
          <router-link :to="'/' + topicSlug + '/newnews'" :class="{ active: route.name === 'newnews' }">
            Archive
          </router-link>
          <router-link :to="'/' + topicSlug + '/wall'" :class="{ active: route.name === 'wall' }">
            Wall
          </router-link>
          <router-link :to="'/' + topicSlug + '/system'" :class="{ active: route.name === 'system' }">
            Explore
          </router-link>
          <router-link :to="'/' + topicSlug + '/settings'" :class="{ active: route.name === 'settings' }">
            Settings
          </router-link>

          <button @click="toggleTheme" class="theme-toggle" :title="theme === 'light' ? 'Switch to dark mode' : 'Switch to light mode'">
            <svg v-if="theme === 'light'" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <circle cx="12" cy="12" r="5"></circle>
              <line x1="12" y1="1" x2="12" y2="3"></line>
              <line x1="12" y1="21" x2="12" y2="23"></line>
              <line x1="4.22" y1="4.22" x2="5.64" y2="5.64"></line>
              <line x1="18.36" y1="18.36" x2="19.78" y2="19.78"></line>
              <line x1="1" y1="12" x2="3" y2="12"></line>
              <line x1="21" y1="12" x2="23" y2="12"></line>
              <line x1="4.22" y1="19.78" x2="5.64" y2="18.36"></line>
              <line x1="18.36" y1="5.64" x2="19.78" y2="4.22"></line>
            </svg>
            <svg v-else width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"></path>
            </svg>
          </button>
        </div>

        <!-- Mobile controls -->
        <div class="mobile-controls">
          <button @click="toggleTheme" class="theme-toggle" aria-label="Toggle theme">
            <svg v-if="theme === 'light'" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <circle cx="12" cy="12" r="5"></circle>
              <line x1="12" y1="1" x2="12" y2="3"></line>
              <line x1="12" y1="21" x2="12" y2="23"></line>
              <line x1="4.22" y1="4.22" x2="5.64" y2="5.64"></line>
              <line x1="18.36" y1="18.36" x2="19.78" y2="19.78"></line>
              <line x1="1" y1="12" x2="3" y2="12"></line>
              <line x1="21" y1="12" x2="23" y2="12"></line>
            </svg>
            <svg v-else width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"></path>
            </svg>
          </button>
          <button class="mobile-menu-btn" @click="toggleMobileMenu" aria-label="Menu">
            <svg v-if="!mobileMenuOpen" width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <line x1="3" y1="12" x2="21" y2="12"></line>
              <line x1="3" y1="6" x2="21" y2="6"></line>
              <line x1="3" y1="18" x2="21" y2="18"></line>
            </svg>
            <svg v-else width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <line x1="18" y1="6" x2="6" y2="18"></line>
              <line x1="6" y1="6" x2="18" y2="18"></line>
            </svg>
          </button>
        </div>

        <!-- Mobile menu -->
        <div v-if="mobileMenuOpen" class="navbar-menu mobile-menu">
          <router-link :to="'/' + topicSlug + '/'" :class="{ active: route.name === 'topnews' }" @click="toggleMobileMenu">Briefing</router-link>
          <router-link :to="'/' + topicSlug + '/newnews'" :class="{ active: route.name === 'newnews' }" @click="toggleMobileMenu">Archive</router-link>
          <router-link :to="'/' + topicSlug + '/wall'" :class="{ active: route.name === 'wall' }" @click="toggleMobileMenu">Wall</router-link>
          <router-link :to="'/' + topicSlug + '/system'" :class="{ active: route.name === 'system' }" @click="toggleMobileMenu">Explore</router-link>
          <router-link :to="'/' + topicSlug + '/settings'" :class="{ active: route.name === 'settings' }" @click="toggleMobileMenu">Settings</router-link>
        </div>
      </div>

      <!-- Kagi-style Scrollable Category Tab Bar -->
      <div v-if="topics.length > 0" class="category-bar">
        <div class="container category-bar-inner">
          <div class="category-tabs" role="tablist" aria-label="News categories">
            <router-link
              to="/"
              class="category-tab"
              :class="{ active: route.name === 'landing' }"
            >
              Overview
            </router-link>
            <router-link
              v-for="t in visibleTopics"
              :key="t.slug"
              :to="'/' + t.slug + '/'"
              class="category-tab"
              :class="{ active: route.name !== 'landing' && topicSlug === t.slug }"
            >
              {{ t.name }}
            </router-link>
          </div>

          <button
            v-if="topics.length > 1"
            type="button"
            class="customize-tabs-btn"
            :class="{ active: showTabCustomizer }"
            title="Customize visible categories"
            @click="showTabCustomizer = !showTabCustomizer"
          >
            Tabs
          </button>
        </div>

        <!-- Local Category Tab Customizer Popover -->
        <div v-if="showTabCustomizer" class="container">
          <div class="tab-customizer">
            <div class="customizer-header">
              <span>Customize categories (saved locally)</span>
              <button type="button" class="close-btn" @click="showTabCustomizer = false">Done</button>
            </div>
            <div class="customizer-list">
              <div v-for="(t, idx) in orderedTopics" :key="t.slug" class="customizer-row">
                <label class="customizer-label">
                  <input
                    type="checkbox"
                    :checked="!isTopicHidden(t.slug)"
                    @change="toggleTopicVisibility(t.slug)"
                  />
                  <span>{{ t.name }}</span>
                </label>
                <div class="order-btns">
                  <button
                    type="button"
                    class="order-btn"
                    :disabled="idx === 0"
                    title="Move left"
                    @click="moveTopicOrder(orderedSlugs, t.slug, -1)"
                  >
                    ↑
                  </button>
                  <button
                    type="button"
                    class="order-btn"
                    :disabled="idx === orderedTopics.length - 1"
                    title="Move right"
                    @click="moveTopicOrder(orderedSlugs, t.slug, 1)"
                  >
                    ↓
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </nav>

    <!-- Main content -->
    <main class="main-content">
      <router-view />
    </main>
  </div>
</template>

<style scoped>
.navbar {
  background: var(--surface-color);
  border-bottom: 1px solid var(--border-color);
  position: sticky;
  top: 0;
  z-index: 100;
}

.navbar-container {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding-top: 0.65rem;
  padding-bottom: 0.65rem;
}

.navbar-brand {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  font-size: 1.2rem;
  font-weight: 700;
  color: var(--text-color);
  text-decoration: none;
}

.logo {
  height: 26px;
  width: auto;
}

.logo-text {
  height: 18px;
  width: auto;
}

.mobile-controls {
  display: none;
  align-items: center;
  gap: 0.25rem;
}

.mobile-menu-btn {
  background: none;
  border: none;
  color: var(--text-color);
  cursor: pointer;
  padding: 0.4rem;
}

.navbar-menu {
  display: flex;
  align-items: center;
  gap: 0.35rem;
}

.navbar-menu a {
  padding: 0.4rem 0.75rem;
  color: var(--text-muted);
  text-decoration: none;
  border-radius: 6px;
  transition: all 0.15s ease;
  font-size: 0.9rem;
  font-weight: 500;
}

.navbar-menu a:hover,
.navbar-menu a.active {
  color: var(--text-color);
  background-color: var(--bg-color);
}

.navbar-menu a.active {
  font-weight: 600;
}

.theme-toggle {
  background: none;
  border: none;
  color: var(--text-muted);
  cursor: pointer;
  padding: 0.45rem;
  border-radius: 6px;
  display: flex;
  align-items: center;
  justify-content: center;
}

.theme-toggle:hover {
  color: var(--text-color);
  background-color: var(--bg-color);
}

/* Category Tab Bar */
.category-bar {
  border-top: 1px solid var(--border-color);
  background: var(--surface-color);
}

.category-bar-inner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
}

.category-tabs {
  display: flex;
  align-items: center;
  gap: 0.25rem;
  overflow-x: auto;
  scrollbar-width: none;
  -ms-overflow-style: none;
}

.category-tabs::-webkit-scrollbar {
  display: none;
}

.category-tab {
  padding: 0.6rem 0.85rem;
  font-size: 0.86rem;
  font-weight: 500;
  color: var(--text-muted);
  white-space: nowrap;
  border-bottom: 2px solid transparent;
  transition: color 0.15s ease, border-color 0.15s ease;
}

.category-tab:hover {
  color: var(--text-color);
}

.category-tab.active {
  color: var(--text-color);
  font-weight: 650;
  border-bottom-color: var(--primary-color);
}

.customize-tabs-btn {
  background: transparent;
  border: 1px solid var(--border-color);
  border-radius: 6px;
  color: var(--text-muted);
  font-size: 0.76rem;
  font-weight: 500;
  padding: 0.25rem 0.55rem;
  cursor: pointer;
  flex-shrink: 0;
}

.customize-tabs-btn:hover,
.customize-tabs-btn.active {
  color: var(--text-color);
  border-color: var(--primary-color);
}

.tab-customizer {
  margin: 0.5rem 0 0.75rem;
  padding: 0.75rem 0.9rem;
  background: var(--bg-color);
  border: 1px solid var(--border-color);
  border-radius: 8px;
}

.customizer-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 0.8rem;
  font-weight: 600;
  color: var(--text-muted);
  margin-bottom: 0.5rem;
}

.close-btn {
  background: none;
  border: none;
  color: var(--primary-color);
  font-size: 0.8rem;
  font-weight: 600;
  cursor: pointer;
  text-decoration: underline;
}

.customizer-list {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
}

.customizer-row {
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
  padding: 0.3rem 0.55rem;
  background: var(--surface-color);
  border: 1px solid var(--border-color);
  border-radius: 6px;
  font-size: 0.82rem;
}

.customizer-label {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  cursor: pointer;
}

.order-btns {
  display: inline-flex;
  gap: 2px;
}

.order-btn {
  background: none;
  border: 1px solid var(--border-color);
  border-radius: 4px;
  color: var(--text-muted);
  font-size: 0.72rem;
  padding: 0 0.3rem;
  cursor: pointer;
}

.order-btn:disabled {
  opacity: 0.3;
  cursor: not-allowed;
}

@media (max-width: 768px) {
  .mobile-controls {
    display: flex;
  }

  .desktop-menu {
    display: none !important;
  }

  .mobile-menu {
    display: flex;
    position: absolute;
    top: 52px;
    left: 0;
    right: 0;
    background: var(--surface-color);
    border-bottom: 1px solid var(--border-color);
    padding: 0.75rem 1rem;
    flex-direction: column;
    box-shadow: var(--shadow);
    z-index: 101;
  }

  .mobile-menu a {
    padding: 0.65rem 0.75rem;
    display: block;
    width: 100%;
  }
}

@media (min-width: 769px) {
  .mobile-menu {
    display: none !important;
  }
}

.main-content {
  flex: 1;
  padding: 1.75rem 0 2.5rem;
}

@media (max-width: 768px) {
  .main-content {
    padding: 1rem 0 2rem;
  }
}
</style>
