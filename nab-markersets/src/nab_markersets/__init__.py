"""PEP 508 marker algebra: a marker as the set of environments it selects.

The supported API is the module paths below. Everything else in the package is
internal and may be renamed or relocated in any release.

    nab_markersets.conversions  MarkerSetCache, PreparedMarkerSets
    nab_markersets.errors       IntractableMarkerSet, UnserializableMarkerSet
    nab_markersets.marker_syntax  extra_equality_name, requires_named_extra
    nab_markersets.markersets   DecisionStore, MarkerSet, factor_membership_marker,
                                intersect_markers, union_markers, variable_names

The package root binds no names, so importing ``nab_markersets`` pulls in no
submodules.
"""
