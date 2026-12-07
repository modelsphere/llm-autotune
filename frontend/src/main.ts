import 'element-plus/dist/index.css'
import { createPinia } from 'pinia'
import { createApp } from 'vue'
import App from './App.vue'
import { loadFeatures } from './features'
import { router } from './router'
import './theme.css'

// Before the router runs: it sends people home, and home depends on it.
void loadFeatures().then(() => {
  const app = createApp(App)
  app.use(createPinia())
  app.use(router)
  app.mount('#app')
})
