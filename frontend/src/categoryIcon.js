const CATEGORY_ICONS = {
  'Electronics': '⚡',
  'Fashion': '👗',
  'Beauty': '💄',
  'Books': '📚',
  'Home & Kitchen': '🏠',
  'Sports': '⚽',
  'Toys': '🎮',
}

export function categoryIcon(category) {
  return CATEGORY_ICONS[category] || '📦'
}
