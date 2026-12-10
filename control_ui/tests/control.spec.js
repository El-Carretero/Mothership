import {test,expect} from '@playwright/test';

test('operator lease, EPICS capture, saved images, analysis, STOP and responsive UI',async({page,context,request})=>{
  const errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.goto('/');
  await expect(page.getByText('IOC 연결됨',{exact:true})).toBeVisible();
  await page.getByRole('button',{name:'제어권 가져오기'}).click();
  await expect(page.getByRole('button',{name:'제어권 반납'})).toBeVisible();
  await page.getByRole('button',{name:'압력 · 유량',exact:true}).click();
  for(const ch of [1,2]){
    const connect=page.getByRole('button',{name:`연결 CH${ch}`,exact:true});
    if(await connect.isEnabled())await connect.click();
    await expect(page.getByRole('button',{name:'출력 시작',exact:true}).nth(ch-1)).toBeEnabled();
  }
  const observer=await context.newPage();
  await observer.goto('/');
  await expect(observer.getByRole('button',{name:'관찰 중 · 제어권 요청'})).toBeVisible();
  await observer.getByRole('button',{name:'관찰 중 · 제어권 요청'}).click();
  await expect(observer.getByRole('status')).toContainText('Another operator');
  await observer.close();
  await page.getByRole('button',{name:'시퀀스 · 촬영',exact:true}).click();
  await page.getByRole('button',{name:'레시피 검증',exact:true}).click();
  await expect(page.locator('.plan-number')).toContainText('202');
  await page.getByRole('button',{name:'모의 실험 시작',exact:true}).click();
  await expect(page.getByText('COMPLETE',{exact:true})).toBeVisible({timeout:60000});
  await page.screenshot({path:'../validation/control-overview.png',fullPage:true});
  await page.getByRole('button',{name:'실험 데이터',exact:true}).click();
  await page.getByRole('button',{name:'열기',exact:true}).first().click();
  await expect(page.getByAltText('nomarski 모의 간섭 영상')).toBeVisible();
  await expect.poll(()=>page.getByAltText('nomarski 모의 간섭 영상').evaluate(img=>img.naturalWidth)).toBe(128);
  await page.getByRole('button',{name:'대표 프레임 분석',exact:true}).click();
  await expect.poll(async()=>{const s=await(await request.get('/api/state')).json();return s.analysis_busy;},{timeout:60000}).toBe(false);
  const runs=await(await request.get('/api/runs')).json();
  await expect.poll(async()=>{const d=await(await request.get('/api/runs/'+runs[0].id)).json();return d.analyses.length;},{timeout:30000}).toBeGreaterThan(0);
  await page.getByRole('button',{name:'분석 결과 새로고침',exact:true}).click();
  await expect.poll(()=>page.getByAltText('nomarski 모의 위상 분석').evaluate(img=>img.naturalWidth)).toBe(128);
  await page.screenshot({path:'../validation/control-data.png',fullPage:true});
  await page.getByRole('button',{name:'전체 중단',exact:true}).click();
  await expect(page.getByRole('status')).toContainText('STOP');
  await page.getByRole('button',{name:'제어권 반납'}).click();
  await expect(page.getByRole('button',{name:'제어권 가져오기'})).toBeVisible();
  await page.setViewportSize({width:768,height:1024});
  await page.getByRole('button',{name:'실험 현황',exact:true}).click();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true);
  await page.screenshot({path:'../validation/control-tablet.png',fullPage:true});
  expect(errors).toEqual([]);
});

test('stale IOC disables output controls',async({page})=>{
  await page.goto('/');
  await expect(page.getByText('IOC 연결됨',{exact:true})).toBeVisible();
  await page.route('**/api/state',route=>route.fulfill({status:503,contentType:'application/json',body:JSON.stringify({detail:'IOC offline'})}));
  await expect(page.getByText('IOC 연결 끊김',{exact:true})).toBeVisible();
  await expect(page.getByRole('button',{name:'전체 중단',exact:true})).toBeDisabled();
  await page.getByRole('button',{name:'압력 · 유량',exact:true}).click();
  await expect(page.getByRole('button',{name:'출력 시작',exact:true}).first()).toBeDisabled();
});

test('invalid pressure edits cannot silently reuse a validated recipe',async({page})=>{
  await page.goto('/');
  await page.getByRole('button',{name:'시퀀스 · 촬영',exact:true}).click();
  await page.getByRole('button',{name:'레시피 검증',exact:true}).click();
  await expect(page.locator('.plan-number')).toContainText('202');
  await page.getByRole('textbox',{name:'압력 조건',exact:true}).fill('invalid');
  await page.getByRole('button',{name:'레시피 검증',exact:true}).click();
  await expect(page.locator('.plan-number')).toHaveCount(0);
  await expect(page.getByRole('button',{name:'모의 실험 시작',exact:true})).toBeDisabled();
  await expect(page.getByRole('status')).toHaveClass(/error/);
});
