import { NotFoundException } from '@nestjs/common';
import { TasksService } from './tasks.service';

describe('TasksService', () => {
  let service: TasksService;
  beforeEach(() => {
    service = new TasksService();
  });

  it('creates tasks with incrementing ids and default status', () => {
    const a = service.create({ title: 'a' });
    const b = service.create({ title: 'b' });
    expect(a.id).toBe(1);
    expect(b.id).toBe(2);
    expect(a.status).toBe('todo');
  });

  it('updates a task', () => {
    const t = service.create({ title: 'a' });
    expect(service.update(t.id, { title: 'z', status: 'done' })).toMatchObject({
      title: 'z',
      status: 'done',
    });
  });

  it('throws NotFoundException for a missing task', () => {
    expect(() => service.findOne(99)).toThrow(NotFoundException);
  });

  it('removes a task', () => {
    const t = service.create({ title: 'a' });
    service.remove(t.id);
    expect(service.findAll()).toHaveLength(0);
  });
});
