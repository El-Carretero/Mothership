import {test,expect} from '@playwright/test';
import {monitorFixture} from './monitor-fixture';

test('Efento environment is read-only, responsive and hides invalid measurements',async({page})=>{
  const report={state:monitorFixture()};
  const now=Date.now()/1000;
  const state=report.state;
  const sensors=['Entrance8467','Oscil_3248','front_1623','Chamber_6216'].map((label,i)=>({id:String(i),label,status:'OK',temperature:20.22+i,humidity:49,temperature_valid:true,humidity_valid:true,sample_time:now-600,sample_age:600,period_s:900,rssi:-60,battery_ok:true}));
  state.environment={enabled:true,connected:true,collector_alive:true,status:'OK',version:'2.2.2',records:9712,last_commit:now,sensors};
  const errors=[],writes=[];
  page.on('pageerror',e=>errors.push(e.message));
  page.on('request',r=>{if(r.method()!=='GET')writes.push(r.url())});
  await page.route('**/api/state',route=>route.fulfill({json:state}));
  await page.goto('/');
  await expect(page.getByRole('heading',{name:'환경 · Efento Monitor'})).toBeVisible();
  await expect(page.getByTestId('temperature').first()).toContainText('20.22');
  await expect(page.getByText('주기 15분',{exact:false})).toHaveCount(4);
  await page.screenshot({path:'../validation/efento-monitor-desktop.png',fullPage:true});
  await page.setViewportSize({width:768,height:1024});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true);
  await page.screenshot({path:'../validation/efento-monitor-tablet.png',fullPage:true});
  state.environment.sensors[0]={...sensors[0],status:'STALE',temperature:null,humidity:null,temperature_valid:false,humidity_valid:false};
  await expect(page.getByTestId('environment-0')).toContainText('측정 지연');
  await expect(page.getByTestId('environment-0').getByTestId('temperature')).toContainText('—');
  for(const name of ['출력 시작','전체 중단','제어권 가져오기','모의 실험 시작'])await expect(page.getByRole('button',{name,exact:true})).toHaveCount(0);
  expect(writes).toEqual([]);expect(errors).toEqual([]);
});
