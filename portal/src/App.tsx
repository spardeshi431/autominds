import { Route, Routes } from "react-router-dom";
import { Nav } from "./components/Nav";
import NewRun from "./pages/NewRun";
import FactoryFloor from "./pages/FactoryFloor";
import Observability from "./pages/Observability";

function Placeholder({ title }: { title: string }) {
  return (
    <section className="card">
      <h1>{title}</h1>
      <p>This page is not built yet.</p>
    </section>
  );
}

export default function App() {
  return (
    <div className="app">
      <Nav />
      <div className="main-col">
        <header className="header">
          <span className="brand">AutoMinds</span>
          <span className="tagline">Autonomous software factory</span>
        </header>
        <main>
          <Routes>
            <Route path="/" element={<Placeholder title="Runs" />} />
            <Route path="/new" element={<NewRun />} />
            <Route path="/runs/:id" element={<FactoryFloor />} />
            <Route path="/runs/:id/observability" element={<Observability />} />
            <Route path="/models" element={<Placeholder title="Models" />} />
            <Route path="/bench" element={<Placeholder title="Bench" />} />
            <Route path="*" element={<Placeholder title="Not found" />} />
          </Routes>
        </main>
      </div>
    </div>
  );
}
