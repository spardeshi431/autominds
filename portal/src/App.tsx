import { Route, Routes } from "react-router-dom";
import { Nav } from "./components/Nav";
import NewRun from "./pages/NewRun";
import FactoryFloor from "./pages/FactoryFloor";
import Observability from "./pages/Observability";
import Runs from "./pages/Runs";
import Models from "./pages/Models";
import Bench from "./pages/Bench";
import { ComingSoon as Transcripts } from "./pages/ComingSoon";
import { ComingSoon as Repo } from "./pages/ComingSoon";
import { ComingSoon as Changes } from "./pages/ComingSoon";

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
            <Route path="/" element={<Runs />} />
            <Route path="/new" element={<NewRun />} />
            <Route path="/runs/:id" element={<FactoryFloor />} />
            <Route path="/runs/:id/observability" element={<Observability />} />
            <Route path="/runs/:id/transcripts" element={<Transcripts title="Transcripts" />} />
            <Route path="/runs/:id/repo" element={<Repo title="Repo" />} />
            <Route path="/runs/:id/changes" element={<Changes title="Changes" />} />
            <Route path="/models" element={<Models />} />
            <Route path="/bench" element={<Bench />} />
            <Route path="*" element={<Placeholder title="Not found" />} />
          </Routes>
        </main>
      </div>
    </div>
  );
}
