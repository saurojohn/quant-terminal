import "./Sidebar.css";

export interface NavItem<View extends string> {
  view: View;
  label: string;
}

export function Sidebar<View extends string>({
  items,
  active,
  onSelect,
}: {
  items: NavItem<View>[];
  active: View;
  onSelect: (view: View) => void;
}) {
  return (
    <aside className="shell-sidebar">
      <div className="shell-sidebar-brand">加密货币期货量化终端</div>
      <nav className="shell-sidebar-nav" role="tablist" aria-label="视图切换" aria-orientation="vertical">
        {items.map((item) => (
          <button
            key={item.view}
            type="button"
            role="tab"
            aria-selected={active === item.view}
            className={
              active === item.view ? "shell-sidebar-item shell-sidebar-item--active" : "shell-sidebar-item"
            }
            onClick={() => onSelect(item.view)}
          >
            {item.label}
          </button>
        ))}
      </nav>
    </aside>
  );
}
