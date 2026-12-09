from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Todo API")

_todos: dict[int, dict] = {}
_next_id = 1


class TodoIn(BaseModel):
    title: str
    done: bool = False


class TodoPatch(BaseModel):
    title: str | None = None
    done: bool | None = None


@app.post("/todos", status_code=201)
def create_todo(body: TodoIn):
    global _next_id
    todo = {"id": _next_id, "title": body.title, "done": body.done}
    _todos[_next_id] = todo
    _next_id += 1
    return todo


@app.get("/todos")
def list_todos():
    return list(_todos.values())


@app.get("/todos/{todo_id}")
def get_todo(todo_id: int):
    if todo_id not in _todos:
        raise HTTPException(status_code=404, detail="todo not found")
    return _todos[todo_id]


@app.patch("/todos/{todo_id}")
def update_todo(todo_id: int, body: TodoPatch):
    if todo_id not in _todos:
        raise HTTPException(status_code=404, detail="todo not found")
    _todos[todo_id].update(body.model_dump(exclude_none=True))
    return _todos[todo_id]


@app.delete("/todos/{todo_id}", status_code=204)
def delete_todo(todo_id: int):
    if todo_id not in _todos:
        raise HTTPException(status_code=404, detail="todo not found")
    del _todos[todo_id]
