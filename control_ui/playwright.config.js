import {defineConfig} from '@playwright/test';
export default defineConfig({testDir:'./tests',timeout:90000,workers:1,
  use:{channel:'msedge',baseURL:'http://127.0.0.1:8765',viewport:{width:1440,height:1100},screenshot:'only-on-failure',trace:'retain-on-failure'},
  reporter:[['list'],['json',{outputFile:'../validation/browser-results.json'}]]});
