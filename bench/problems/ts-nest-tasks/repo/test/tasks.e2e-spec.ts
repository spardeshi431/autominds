import { INestApplication } from '@nestjs/common';
import { Test } from '@nestjs/testing';
import request from 'supertest';
import { AppModule } from '../src/app.module';
import { configureApp } from '../src/app.setup';

describe('Tasks (e2e)', () => {
  let app: INestApplication;

  beforeEach(async () => {
    const moduleRef = await Test.createTestingModule({ imports: [AppModule] }).compile();
    app = configureApp(moduleRef.createNestApplication());
    await app.init();
  });

  afterEach(async () => {
    await app.close();
  });

  it('POST /tasks creates a task', async () => {
    const res = await request(app.getHttpServer()).post('/tasks').send({ title: 'write docs' });
    expect(res.status).toBe(201);
    expect(res.body).toMatchObject({ id: 1, title: 'write docs', status: 'todo' });
  });

  it('POST /tasks without title is 400', async () => {
    const res = await request(app.getHttpServer()).post('/tasks').send({});
    expect(res.status).toBe(400);
  });

  it('strips unknown body fields', async () => {
    const res = await request(app.getHttpServer()).post('/tasks').send({ title: 'x', admin: true });
    expect(res.body.admin).toBeUndefined();
  });

  it('GET /tasks lists, GET /tasks/:id 404s and 400s', async () => {
    const http = app.getHttpServer();
    await request(http).post('/tasks').send({ title: 'one' });
    expect((await request(http).get('/tasks')).body).toHaveLength(1);
    expect((await request(http).get('/tasks/42')).status).toBe(404);
    expect((await request(http).get('/tasks/abc')).status).toBe(400);
  });

  it('PATCH and DELETE work', async () => {
    const http = app.getHttpServer();
    await request(http).post('/tasks').send({ title: 'one' });
    const patched = await request(http).patch('/tasks/1').send({ title: 'uno' });
    expect(patched.body.title).toBe('uno');
    expect((await request(http).delete('/tasks/1')).status).toBe(204);
    expect((await request(http).get('/tasks/1')).status).toBe(404);
  });
});
