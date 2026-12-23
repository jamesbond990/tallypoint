"""
Name normalization utilities for TallyPoint.
Prevents duplicates from case variations and whitespace inconsistencies.
"""

import re


def normalize_name(name: str) -> str:
    """
    Normalize a name to Title Case with trimmed whitespace.
    
    Examples:
        >>> normalize_name("  john  doe  ")
        'John Doe'
        >>> normalize_name("JANE SMITH")
        'Jane Smith'
        >>> normalize_name("bob   jones")
        'Bob Jones'
    
    Requirements: 1.1, 1.2, 1.3, 2.1, 2.2, 2.3
    """
    if not name:
        return ""
    
    # Trim leading and trailing whitespace
    normalized = name.strip()
    
    # Collapse multiple consecutive spaces to single spaces
    normalized = re.sub(r'\s+', ' ', normalized)
    
    # Convert to Title Case
    normalized = normalized.title()
    
    return normalized
