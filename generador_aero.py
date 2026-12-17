        location_query = input("Introduce el nombre del pueblo o municipio: ").strip()

    if not location_query:
        print("Error: debes introducir una localidad.")
        return

    try:
        print(f"Buscando coordenadas para '{location_query}'...")
        lat, lon, elevation = resolve_location(location_query)
        print(
            f"Localizado: Lat={lat:.4f}, Lon={lon:.4f}, "
            f"elevación={elevation:.1f} m MSL"
        )

        print("Descargando datos meteorológicos...")
        dataset = fetch_open_meteo_dataset(lat, lon, elevation)

        print("\n" + "=" * 70)
        print("METAR SINTÉTICO:")
        print(build_metar(dataset, elevation))
        print("=" * 70)
        print("TAF SINTÉTICO:")
        print(build_taf(dataset))
        print("=" * 70)
        print("AVISO: información no oficial. No utilizar para operaciones de vuelo.")

    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            print("Error HTTP 429: Open-Meteo está limitando temporalmente las peticiones.")
            print("Espera unos minutos antes de volver a consultar.")
        else:
            print(f"Error HTTP {exc.code}: {exc.reason}")
    except Exception as exc:
        print(f"Error al procesar la solicitud: {exc}")


if __name__ == "__main__":
    main()
