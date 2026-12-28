import 'element-plus/dist/index.css'
import { createPinia } from 'pinia'
import { createApp } from 'vue'
import App from './App.vue'
import { bindSession } from './api/client'
import { router } from './router'
import { useAuthStore } from './stores/auth'
import './theme.css'

const app = createApp(App)
app.use(createPinia())
bindSession(useAuthStore())
app.use(router)
app.mount('#app')
