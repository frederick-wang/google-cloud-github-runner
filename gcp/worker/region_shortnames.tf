locals {
  regions = [var.region]
  _region_cardinal = {
    southeast = "se"
  }
  _region_geo = {
    australia = "o"
  }
  _region_tokens = {
    for v in local.regions : v => regexall("(?:[a-z]+)|(?:[0-9]+)", v)
  }
  region_shortnames = {
    for k, v in local._region_tokens : k => join("", [
      lookup(local._region_geo, v[0], substr(v[0], 0, 1)),
      lookup(local._region_cardinal, v[1], substr(v[1], 0, 1)),
      v[2]
    ])
  }
}
