import {test,expect} from '@playwright/test';
import {monitorFixture} from './monitor-fixture';

test('real telemetry monitor renders without any actuation controls',async({page})=>{
  const report={state:monitorFixture()};
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  await page.route('**/api/state',route=>route.fulfill({json:report.state}));
  await page.goto('/');
  await expect(page.getByRole('heading',{name:'장비 연결 현황',exact:true})).toBeVisible();
  await expect(page.getByText('READ ONLY',{exact:true})).toBeVisible();
  await expect(page.getByText('COM4',{exact:true})).toBeVisible();
  await expect(page.getByText('COM5',{exact:true})).toBeVisible();
  await expect(page.getByText('DISCOVERED',{exact:true})).toHaveCount(2);
  for(const name of ['출력 시작','전체 중단','제어권 가져오기','모의 실험 시작']) {
    await expect(page.getByRole('button',{name,exact:true})).toHaveCount(0);
  }
  await page.screenshot({path:'../validation/pc01-monitor-desktop.png',fullPage:true});
  await page.setViewportSize({width:768,height:1024});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true);
  await page.screenshot({path:'../validation/pc01-monitor-tablet.png',fullPage:true});
  expect(errors).toEqual([]);
});
