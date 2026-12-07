<template>
  <div class="min-h-screen bg-dark-200 text-text-primary">
    <AdminShell v-if="showGrayShell" />
    <AdminNavbar v-else-if="showNavbar" />
    <div v-if="!showGrayShell" :class="isAuthenticated ? 'pt-0' : ''">
      <router-view />
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import { useAuthStore } from '@/stores/auth.js'
import AdminNavbar from '@/components/AdminNavbar.vue'
import AdminShell from '@/components/AdminShell.vue'

const authStore = useAuthStore()
const route = useRoute()
const isAuthenticated = computed(() => authStore.isAuthenticated)
const isDetached = computed(() => route.query.mode === 'detached')
const showNavbar = computed(() => isAuthenticated.value && !isDetached.value)
// The new navigation is now the default. Keep an explicit legacy escape
// hatch and preserve the detached-window behavior.
const showGrayShell = computed(() => showNavbar.value && route.query.shell !== 'legacy')
</script>
