import { INestApplication } from '@nestjs/common';
import { Test } from '@nestjs/testing';
import request from 'supertest';
import { AppModule } from '../../src/app.module';
import { configureApp } from '../../src/app.setup';

const PAST = '2000-01-01';
const FUTURE = '2999-12-31';

let app: INestApplication;
let http: any;

beforeEach(async () => {
  const moduleRef = await Test.createTestingModule({ imports: [AppModule] }).compile();
  app = configureApp(moduleRef.createNestApplication());
  await app.init();
  http = app.getHttpServer();
});
afterEach(async () => {
  await app.close();
});

const create = async (body: object) => {
  const res = await request(http).post('/tasks').send(body);
  expect(res.status).toBe(201);
  return res.body;
};
const advance = async (id: number, to: string) => request(http).patch(`/tasks/${id}`).send({ status: to });
const finish = async (id: number) => {
  expect((await advance(id, 'in_progress')).status).toBe(200);
  expect((await advance(id, 'done')).status).toBe(200);
};
const titles = (res: request.Response) => res.body.map((t: any) => t.title);

describe('assignee and due date', () => {
  it('stores assignee and dueDate and defaults them to null', async () => {
    const a = await create({ title: 'a', assignee: 'ann', dueDate: FUTURE });
    expect(a).toMatchObject({ title: 'a', status: 'todo', assignee: 'ann', dueDate: FUTURE });
    const b = await create({ title: 'b' });
    expect(b.assignee).toBeNull();
    expect(b.dueDate).toBeNull();
    const got = await request(http).get(`/tasks/${a.id}`);
    expect(got.body).toMatchObject({ assignee: 'ann', dueDate: FUTURE });
  });

  it('rejects an invalid dueDate or assignee with 400 on POST and PATCH', async () => {
    for (const dueDate of ['tomorrow', '2026-13-45', '2026-02-30', 20260101]) {
      expect((await request(http).post('/tasks').send({ title: 'x', dueDate })).status).toBe(400);
    }
    expect((await request(http).post('/tasks').send({ title: 'x', assignee: '' })).status).toBe(400);
    expect((await request(http).post('/tasks').send({ title: 'x', assignee: 'a'.repeat(51) })).status).toBe(400);
    const t = await create({ title: 'ok' });
    expect((await request(http).patch(`/tasks/${t.id}`).send({ dueDate: 'soon' })).status).toBe(400);
    expect((await request(http).patch(`/tasks/${t.id}`).send({ assignee: '' })).status).toBe(400);
  });

  it('PATCH updates assignee and dueDate', async () => {
    const t = await create({ title: 'x' });
    const res = await request(http).patch(`/tasks/${t.id}`).send({ assignee: 'bob', dueDate: PAST });
    expect(res.status).toBe(200);
    expect(res.body).toMatchObject({ title: 'x', assignee: 'bob', dueDate: PAST });
  });
});

describe('GET /tasks filters', () => {
  beforeEach(async () => {
    await create({ title: 't1', assignee: 'ann', dueDate: PAST });
    await create({ title: 't2', assignee: 'bob', dueDate: FUTURE });
    await create({ title: 't3', assignee: 'ann' });
    const t4 = await create({ title: 't4', assignee: 'ann', dueDate: PAST });
    await finish(t4.id);
    const t5 = await create({ title: 't5', dueDate: PAST });
    await advance(t5.id, 'in_progress');
  });

  it('returns all tasks in creation order without filters', async () => {
    const res = await request(http).get('/tasks');
    expect(res.status).toBe(200);
    expect(titles(res)).toEqual(['t1', 't2', 't3', 't4', 't5']);
  });

  it('filters by status', async () => {
    expect(titles(await request(http).get('/tasks?status=done'))).toEqual(['t4']);
    expect(titles(await request(http).get('/tasks?status=in_progress'))).toEqual(['t5']);
    expect(titles(await request(http).get('/tasks?status=todo'))).toEqual(['t1', 't2', 't3']);
  });

  it('filters by exact assignee', async () => {
    expect(titles(await request(http).get('/tasks?assignee=ann'))).toEqual(['t1', 't3', 't4']);
    expect(titles(await request(http).get('/tasks?assignee=ANN'))).toEqual([]);
  });

  it('overdue=true returns unfinished tasks due before today; overdue=false the rest', async () => {
    expect(titles(await request(http).get('/tasks?overdue=true'))).toEqual(['t1', 't5']);
    expect(titles(await request(http).get('/tasks?overdue=false'))).toEqual(['t2', 't3', 't4']);
  });

  it('combines filters with AND', async () => {
    expect(titles(await request(http).get('/tasks?assignee=ann&overdue=true'))).toEqual(['t1']);
    expect(titles(await request(http).get('/tasks?assignee=ann&status=done&overdue=false'))).toEqual(['t4']);
    expect(titles(await request(http).get('/tasks?status=in_progress&assignee=ann'))).toEqual([]);
  });

  it('answers 400 for invalid query values', async () => {
    for (const q of ['status=blocked', 'overdue=maybe', 'overdue=1', 'assignee=']) {
      expect((await request(http).get(`/tasks?${q}`)).status).toBe(400);
    }
  });
});

describe('status transitions (change request)', () => {
  it('allows todo -> in_progress -> done', async () => {
    const t = await create({ title: 'x' });
    const a = await advance(t.id, 'in_progress');
    expect(a.status).toBe(200);
    expect(a.body.status).toBe('in_progress');
    const b = await advance(t.id, 'done');
    expect(b.status).toBe(200);
    expect(b.body.status).toBe('done');
  });

  it('answers 409 for skipping or going backwards', async () => {
    const t = await create({ title: 'x' });
    const skip = await advance(t.id, 'done');
    expect(skip.status).toBe(409);
    expect(skip.body.statusCode).toBe(409);
    await advance(t.id, 'in_progress');
    expect((await advance(t.id, 'todo')).status).toBe(409);
    await advance(t.id, 'done');
    expect((await advance(t.id, 'in_progress')).status).toBe(409);
    expect((await advance(t.id, 'todo')).status).toBe(409);
    expect((await request(http).get(`/tasks/${t.id}`)).body.status).toBe('done');
  });

  it('treats an unchanged status as a no-op 200 and applies other fields', async () => {
    const t = await create({ title: 'x' });
    const res = await request(http).patch(`/tasks/${t.id}`).send({ status: 'todo', title: 'y' });
    expect(res.status).toBe(200);
    expect(res.body).toMatchObject({ status: 'todo', title: 'y' });
  });

  it('a rejected transition changes nothing; invalid status stays 400, unknown id 404', async () => {
    const t = await create({ title: 'x' });
    const res = await request(http).patch(`/tasks/${t.id}`).send({ status: 'done', title: 'changed', assignee: 'zed' });
    expect(res.status).toBe(409);
    const got = (await request(http).get(`/tasks/${t.id}`)).body;
    expect(got).toMatchObject({ title: 'x', status: 'todo', assignee: null });
    expect((await advance(t.id, 'blocked')).status).toBe(400);
    expect((await advance(9999, 'in_progress')).status).toBe(404);
  });

  it('POST with a status other than todo is 400; todo is accepted', async () => {
    expect((await request(http).post('/tasks').send({ title: 'x', status: 'done' })).status).toBe(400);
    expect((await request(http).post('/tasks').send({ title: 'x', status: 'in_progress' })).status).toBe(400);
    const ok = await request(http).post('/tasks').send({ title: 'x', status: 'todo' });
    expect(ok.status).toBe(201);
    expect(ok.body.status).toBe('todo');
  });
});
