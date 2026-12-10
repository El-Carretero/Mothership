import {test,expect} from '@playwright/test';
import {monitorFixture} from './monitor-fixture';

test('hardware console: authenticate, arm explicitly, bounded control, STOP and no trigger replay',async({page})=>{
  const s=monitorFixture();Object.assign(s,{read_only:false,control_capable:true,gateway_read_only:false,armed:false,phase:'OBSERVING',owner:null,lease_remaining:15,limits:{'1':{flow_max:1500,pressure_trip:230},'2':{flow_max:1500,pressure_trip:530}},trigger_hold_seconds:60,trigger_tolerance_mbar:1.5,pressure_history_seconds:0});
  for(const ch of Object.values(s.channels))Object.assign(ch,{flow_age:.1,stop_confirmed:false,manual:0,mode:'MANUAL'});
  const commands=[];
  await page.route('**/api/state',route=>route.fulfill({json:s}));
  await page.route('**/api/auth',route=>route.fulfill({json:{authenticated:true}}));
  await page.route('**/api/commands',async route=>{
    const c=route.request().postDataJSON();commands.push(c);
    if(c.action==='claim')s.owner=c.client;
    if(c.action==='arm'){s.armed=true;s.phase='ARMED';for(const ch of Object.values(s.channels)){ch.state='IDLE';ch.stop_confirmed=true}}
    if(c.action==='stop'){s.armed=false;s.phase='DISARMED'}
    if(c.action==='trigger'){await route.abort();return}
    await route.fulfill({json:{id:c.id,status:'completed',message:'Mock receipt'}});
  });
  await page.route('**/api/commands/*',route=>route.fulfill({json:{}}));
  await page.goto('/');await expect(page.getByRole('heading',{name:'실험 제어실'})).toBeVisible();
  await expect(page.getByRole('button',{name:'출력 시작',exact:true}).first()).toBeDisabled();
  await page.getByLabel('운영자 키').fill('mock-operator-key');await page.getByRole('button',{name:'인증',exact:true}).click();
  await page.getByRole('button',{name:'제어권 가져오기'}).click();
  await page.getByRole('button',{name:'장비 연결',exact:true}).click();
  await expect(page.getByRole('dialog')).toBeVisible();
  expect(commands.some(c=>c.action==='arm')).toBeFalsy();
  await page.getByRole('checkbox').check();await page.getByRole('button',{name:'확인 · 실행'}).click();
  await expect(page.getByLabel('CH1 설정값')).toBeEnabled();
  await page.getByLabel('CH1 설정값').fill('1500');await page.getByRole('button',{name:'설정 적용',exact:true}).first().click();
  await expect.poll(()=>commands.find(c=>c.action==='apply')?.settings.manual).toBe(1500);
  expect(commands.some(c=>c.action==='start'||c.action==='capture'||c.action==='trigger')).toBeFalsy();
  await page.screenshot({path:'../validation/hardware-console-desktop.png',fullPage:true});
  await page.setViewportSize({width:820,height:1180});await page.screenshot({path:'../validation/hardware-console-tablet.png',fullPage:true});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy();
  await page.getByRole('button',{name:'트리거 1회',exact:true}).click();await page.getByRole('checkbox').check();await page.getByRole('button',{name:'확인 · 실행'}).click();
  await expect(page.getByRole('status')).toContainText('자동 재전송하지 않습니다');
  expect(commands.filter(c=>c.action==='trigger')).toHaveLength(1);
  await page.getByRole('button',{name:/전체 중단/}).click();
  await expect.poll(()=>commands.at(-1)?.action).toBe('stop');
  await expect(page.getByRole('button',{name:'출력 시작',exact:true}).first()).toBeDisabled();
  await expect(page.getByRole('button',{name:'출력 권한 끄기',exact:true})).toBeEnabled();
});

test('HTTP observer cannot authenticate or actuate; stale hardware disables commands',async({page})=>{
  const s=monitorFixture();Object.assign(s,{control_capable:true,gateway_read_only:true,operator_url:'https://pc01.example:8766',limits:{'1':{flow_max:1500,pressure_trip:230},'2':{flow_max:1500,pressure_trip:530}},trigger_hold_seconds:60,trigger_tolerance_mbar:1.5});
  await page.route('**/api/state',r=>r.fulfill({json:s}));await page.goto('/');
  await expect(page.getByRole('link',{name:/제어 화면 열기/})).toHaveAttribute('href',s.operator_url);
  await expect(page.getByLabel('운영자 키')).toHaveCount(0);
  for(const name of ['출력 시작','설정 적용','트리거 1회','트리거 + 촬영'])await expect(page.getByRole('button',{name,exact:true}).first()).toBeDisabled();
  await page.setViewportSize({width:390,height:844});expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy();
});
